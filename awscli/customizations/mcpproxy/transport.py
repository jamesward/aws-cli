# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Client side of the MCP Streamable HTTP transport, signed with SigV4.

Implements the parts of the transport a stdio relay needs: POSTing
client messages, reading ``application/json`` or ``text/event-stream``
replies, tracking ``Mcp-Session-Id`` and ``MCP-Protocol-Version``, and
terminating the session with ``DELETE``.
"""

import json
import logging
import threading

from botocore.awsrequest import AWSRequest

LOG = logging.getLogger(__name__)

SESSION_ID_HEADER = 'Mcp-Session-Id'
PROTOCOL_VERSION_HEADER = 'MCP-Protocol-Version'

_SENSITIVE_HEADERS = frozenset(
    {'authorization', 'x-amz-security-token', 'x-amz-date'}
)


class TransportError(Exception):
    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body


class AuthRejectedError(TransportError):
    """The endpoint rejected the request's credentials (HTTP 401/403)."""


class SessionExpiredError(TransportError):
    """The endpoint no longer recognizes the session (HTTP 404)."""


def _is_response(message):
    return (
        isinstance(message, dict)
        and 'method' not in message
        and ('result' in message or 'error' in message)
    )


class StreamableHttpClient:
    """One MCP session against one endpoint, signed by one signer."""

    def __init__(
        self,
        endpoint,
        signer,
        http_session,
        long_http_session=None,
        headers=None,
        sensitive_headers=(),
        user_agent=None,
    ):
        self.endpoint = endpoint
        self.signer = signer
        self._http = http_session
        self._long_http = long_http_session or http_session
        self._headers = dict(headers or {})
        self._sensitive = _SENSITIVE_HEADERS | {
            h.lower() for h in sensitive_headers
        }
        # A zero argument callable, so the value can include details that
        # are only known once the MCP client has sent ``initialize``.
        self._user_agent = user_agent
        self.session_id = None
        self.protocol_version = None
        self._lock = threading.Lock()

    def reset_session(self):
        with self._lock:
            self.session_id = None
            self.protocol_version = None

    def post(self, message, on_message, long_running=False):
        """POST a JSON-RPC message (or batch) to the endpoint.

        Every JSON-RPC message the endpoint returns, whether as a JSON body
        or as server-sent events, is passed to ``on_message`` in order.
        When ``message`` is a request, reading stops once its response
        arrives. ``initialize`` responses update the negotiated session ID
        and protocol version.
        """
        body = json.dumps(message, separators=(',', ':')).encode('utf-8')
        request_id = None
        is_initialize = False
        if isinstance(message, dict) and 'method' in message:
            request_id = message.get('id')
            is_initialize = message['method'] == 'initialize'
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json, text/event-stream',
            **self._headers,
        }
        self._add_user_agent(headers)
        with self._lock:
            if self.session_id and not is_initialize:
                headers[SESSION_ID_HEADER] = self.session_id
            if self.protocol_version and not is_initialize:
                headers[PROTOCOL_VERSION_HEADER] = self.protocol_version
        response = self._send('POST', body, headers, long_running)
        try:
            if is_initialize:
                session_id = response.headers.get(SESSION_ID_HEADER)
                if session_id:
                    with self._lock:
                        self.session_id = session_id

            def deliver(msg):
                if (
                    is_initialize
                    and _is_response(msg)
                    and msg.get('id') == request_id
                ):
                    version = (msg.get('result') or {}).get('protocolVersion')
                    if version:
                        with self._lock:
                            self.protocol_version = version
                on_message(msg)

            complete = self._read_messages(response, request_id, deliver)
        except BaseException:
            complete = False
            raise
        finally:
            _finish(response, complete)

    def _add_user_agent(self, headers):
        user_agent = self._user_agent() if self._user_agent else None
        if user_agent:
            headers['User-Agent'] = user_agent

    def close(self):
        """Terminate the session on the server, ignoring failures."""
        with self._lock:
            session_id = self.session_id
            self.session_id = None
        if not session_id:
            return
        headers = {SESSION_ID_HEADER: session_id}
        if self.protocol_version:
            headers[PROTOCOL_VERSION_HEADER] = self.protocol_version
        self._add_user_agent(headers)
        try:
            response = self._send('DELETE', b'', headers, False, check=False)
            _finish(response, complete=False)
        except Exception as e:
            LOG.debug('Failed to terminate MCP session: %s', e)

    def _send(self, method, body, headers, long_running, check=True):
        request = AWSRequest(
            method=method, url=self.endpoint, data=body, headers=headers
        )
        request.stream_output = True
        self.signer.sign(request)
        prepared = request.prepare()
        LOG.debug(
            '%s %s headers=%s', method, self.endpoint, self._redact(prepared)
        )
        http = self._long_http if long_running else self._http
        response = http.send(prepared)
        LOG.debug(
            '%s %s -> HTTP %s', method, self.endpoint, response.status_code
        )
        if check and response.status_code >= 400:
            self._raise_for_status(response, headers)
        return response

    def _raise_for_status(self, response, headers):
        status = response.status_code
        try:
            text = response.content.decode('utf-8', 'replace').strip()
        except Exception:
            text = ''
        finally:
            response.raw.release_conn()
        message = f'HTTP {status}'
        if text:
            message = f'{message}: {text}'
        if status in (401, 403):
            raise AuthRejectedError(message, status, text)
        if status == 404 and SESSION_ID_HEADER in headers:
            raise SessionExpiredError(message, status, text)
        raise TransportError(message, status, text)

    def _read_messages(self, response, request_id, on_message):
        """Deliver the messages in ``response``.

        Returns whether the body was read to the end, which decides if the
        connection can be reused.
        """
        if response.status_code == 202:
            response.content
            return True
        content_type = response.headers.get('Content-Type', '').lower()
        if content_type.startswith('text/event-stream'):
            for msg in iter_sse_messages(response.raw):
                on_message(msg)
                if (
                    request_id is not None
                    and _is_response(msg)
                    and msg.get('id') == request_id
                ):
                    # The server may keep the stream open, so the
                    # connection cannot go back into the pool.
                    return False
            return True
        data = response.content
        if not data.strip():
            return True
        try:
            payload = json.loads(data)
        except ValueError:
            raise TransportError(
                'Endpoint returned a non JSON response',
                response.status_code,
                data.decode('utf-8', 'replace'),
            )
        for msg in payload if isinstance(payload, list) else [payload]:
            on_message(msg)
        return True

    def _redact(self, prepared):
        return {
            k: '[REDACTED]' if k.lower() in self._sensitive else v
            for k, v in prepared.headers.items()
        }


def _finish(response, complete):
    if not complete:
        response.raw.close()
    response.raw.release_conn()


def iter_sse_messages(raw):
    """Yield JSON-RPC messages from a ``text/event-stream`` body.

    ``raw`` is a urllib3 response read incrementally, so messages are
    delivered as each event arrives rather than when the stream ends.
    """
    data_lines = []
    event_type = None
    for line in _iter_lines(raw):
        if not line:
            if data_lines and event_type in (None, '', 'message'):
                data = '\n'.join(data_lines)
                try:
                    yield json.loads(data)
                except ValueError:
                    LOG.debug('Ignoring non JSON SSE event: %r', data)
            data_lines = []
            event_type = None
            continue
        if line.startswith(':'):
            continue
        field, _, value = line.partition(':')
        if value.startswith(' '):
            value = value[1:]
        if field == 'data':
            data_lines.append(value)
        elif field == 'event':
            event_type = value


def _iter_lines(raw):
    buffer = b''
    # amt=None yields each transfer chunk as it arrives for chunked bodies.
    for chunk in raw.stream(None, decode_content=True):
        buffer += chunk
        while True:
            index = _line_end(buffer)
            if index is None:
                break
            end, size = index
            yield buffer[:end].decode('utf-8')
            buffer = buffer[end + size :]
    if buffer:
        yield buffer.rstrip(b'\r').decode('utf-8')
    yield ''


def _line_end(buffer):
    # SSE allows CRLF, LF, or CR line endings.
    cr = buffer.find(b'\r')
    lf = buffer.find(b'\n')
    if cr == -1 and lf == -1:
        return None
    if cr != -1 and (lf == -1 or cr < lf):
        if cr + 1 == len(buffer):
            # A CR at the end of the buffer may be the start of a CRLF.
            return None
        if buffer[cr + 1 : cr + 2] == b'\n':
            return cr, 2
        return cr, 1
    return lf, 1
