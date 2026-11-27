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
"""Relays MCP JSON-RPC messages between stdio and a remote MCP endpoint.

The relay is transparent: the MCP client's ``initialize`` goes to the
endpoint, so the endpoint's own capabilities, instructions and server info
reach the client unchanged. On top of plain forwarding it:

* injects ``--metadata`` key/value pairs into each message's ``_meta``,
* hides tools without ``readOnlyHint`` in ``--read-only`` mode,
* lets the agent pick a profile per tool call through an ``aws_profile``
  argument, routing that call over a dedicated session signed with that
  profile's credentials,
* bounds tool calls with ``--tool-timeout`` and turns transport and
  credential failures into tool errors the agent can act on.
"""

import itertools
import json
import logging
import threading

from botocore.exceptions import (
    CredentialRetrievalError,
    SSOTokenLoadError,
    TokenRetrievalError,
    UnauthorizedSSOTokenError,
)
from botocore.exceptions import (
    NoCredentialsError as BotocoreNoCredentialsError,
)

from awscli.customizations.mcpproxy.auth import NoCredentialsError
from awscli.customizations.mcpproxy.transport import (
    AuthRejectedError,
    SessionExpiredError,
    TransportError,
)

LOG = logging.getLogger(__name__)

PROFILE_ARGUMENT = 'aws_profile'

# Tools on the AWS MCP Server that act with the caller's AWS identity and
# therefore accept a per-call profile override.
AUTH_REQUIRING_TOOLS = frozenset(
    {
        'aws___call_aws',
        'aws___run_script',
        'aws___get_presigned_url',
        'aws___get_tasks',
        'aws___suggest_aws_commands',
    }
)

_CREDENTIAL_ERRORS = (
    AuthRejectedError,
    NoCredentialsError,
    BotocoreNoCredentialsError,
    CredentialRetrievalError,
    SSOTokenLoadError,
    TokenRetrievalError,
    UnauthorizedSSOTokenError,
)

INTERNAL_ERROR = -32603
PARSE_ERROR = -32700
DEFAULT_CLIENT_INFO = {'name': 'aws-cli-mcp-proxy', 'version': '1.0'}
DEFAULT_PROTOCOL_VERSION = '2025-06-18'


def is_response(message):
    return (
        isinstance(message, dict)
        and 'method' not in message
        and ('result' in message or 'error' in message)
    )


def tool_error_result(request_id, text):
    return {
        'jsonrpc': '2.0',
        'id': request_id,
        'result': {
            'content': [{'type': 'text', 'text': text}],
            'isError': True,
        },
    }


def error_response(request_id, code, message):
    return {
        'jsonrpc': '2.0',
        'id': request_id,
        'error': {'code': code, 'message': message},
    }


class Backend:
    """A session with the endpoint, signed as one AWS profile."""

    def __init__(self, name, client, credentials, metadata, init_params):
        self.name = name
        self.client = client
        self.credentials = credentials
        self.metadata = metadata
        # Callable returning the MCP client's ``initialize`` params, used to
        # open sessions the MCP client did not open itself.
        self._init_params = init_params
        self._init_lock = threading.Lock()
        self.initialized = False
        self._ids = itertools.count(1)

    def send(self, message, on_message, long_running=False):
        """Send ``message``, recovering once from expired sessions and
        rejected credentials."""
        message = self._with_metadata(message)
        for attempt in (1, 2):
            try:
                self.client.post(message, on_message, long_running)
                return
            except SessionExpiredError:
                if attempt == 2:
                    raise
                LOG.debug('Session expired for %s, reinitializing', self.name)
                self.client.reset_session()
                self.initialized = False
                self.ensure_initialized()
            except AuthRejectedError:
                if attempt == 2:
                    raise
                # Credentials may have been rotated or the user may have
                # signed in again; resolve them afresh and retry once. A
                # rejected request was never executed, so this is safe.
                LOG.debug('Credentials rejected for %s, reloading', self.name)
                self.credentials.invalidate()

    def notify(self, message):
        try:
            self.send(message, lambda _: None)
        except Exception as e:
            LOG.debug('Failed to deliver %s to %s: %s', message, self.name, e)

    def ensure_initialized(self):
        with self._init_lock:
            if self.initialized:
                return
            request_id = f'mcp-proxy-init-{next(self._ids)}'
            init = {
                'jsonrpc': '2.0',
                'id': request_id,
                'method': 'initialize',
                'params': self._init_params(),
            }
            replies = []

            def on_message(msg):
                if is_response(msg) and msg.get('id') == request_id:
                    replies.append(msg)

            self.client.post(self._with_metadata(init), on_message)
            if not replies:
                raise TransportError('Endpoint did not answer initialize')
            if 'error' in replies[0]:
                raise TransportError(
                    'Endpoint rejected initialize: '
                    f'{replies[0]["error"].get("message")}'
                )
            self.client.post(
                {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                lambda _: None,
            )
            self.initialized = True

    def close(self):
        self.client.close()

    def _with_metadata(self, message):
        if not self.metadata or not isinstance(message, dict):
            return message
        params = message.get('params')
        if not isinstance(params, dict):
            return message
        params = dict(params)
        existing = params.get('_meta')
        if isinstance(existing, dict):
            for key in self.metadata.keys() & existing.keys():
                LOG.debug(
                    'Keeping existing _meta value for %s over --metadata', key
                )
            params['_meta'] = {**self.metadata, **existing}
        else:
            params['_meta'] = dict(self.metadata)
        return {**message, 'params': params}


class _Pending:
    def __init__(self, method, backend):
        self.method = method
        self.backend = backend


class MessageWriter:
    """Writes newline delimited JSON-RPC messages to the MCP client."""

    def __init__(self, stream):
        self._stream = stream
        self._lock = threading.Lock()
        self.closed = False

    def write(self, message):
        data = json.dumps(message, separators=(',', ':'), ensure_ascii=False)
        with self._lock:
            if self.closed:
                return
            try:
                self._stream.write(data.encode('utf-8') + b'\n')
                self._stream.flush()
            except (BrokenPipeError, OSError, ValueError):
                LOG.debug('MCP client closed stdout')
                self.closed = True


class StdioRelay:
    def __init__(
        self,
        default_backend,
        backend_factory,
        writer=None,
        default_profile=None,
        allowed_profiles=(),
        read_only=False,
        tool_timeout=None,
        on_initialize=None,
    ):
        self._default = default_backend
        self._backend_factory = backend_factory
        self._writer = writer
        self._default_profile = default_profile
        self._allowed_profiles = list(dict.fromkeys(allowed_profiles))
        # Mirrors the standalone proxy: switching needs a named default and
        # at least one other profile to switch to.
        self._switching = bool(default_profile) and (
            len(self._allowed_profiles) >= 2
        )
        self._read_only = read_only
        self._tool_timeout = tool_timeout
        self._on_initialize = on_initialize

        self._lock = threading.Lock()
        self._pending = {}
        self._server_requests = {}
        self._server_request_ids = itertools.count(1)
        self._backends = {}
        self._backends_lock = threading.Lock()
        # Tool name -> whether the endpoint marks it readOnlyHint.
        self._tool_read_only = {}
        self._internal_ids = itertools.count(1)
        self._init_params = None

    # -- lifecycle ---------------------------------------------------------

    def set_writer(self, writer):
        self._writer = writer

    def init_params(self):
        return self._init_params or {
            'protocolVersion': DEFAULT_PROTOCOL_VERSION,
            'capabilities': {},
            'clientInfo': DEFAULT_CLIENT_INFO,
        }

    def run(self, reader):
        try:
            for line in iter(reader.readline, b''):
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError as e:
                    self._writer.write(
                        error_response(None, PARSE_ERROR, f'Parse error: {e}')
                    )
                    continue
                for item in (
                    message if isinstance(message, list) else [message]
                ):
                    self.dispatch(item)
        finally:
            self.close()

    def close(self):
        with self._backends_lock:
            backends = [self._default, *self._backends.values()]
            self._backends.clear()
        for backend in backends:
            backend.close()

    # -- client -> endpoint ------------------------------------------------

    def dispatch(self, message):
        if not isinstance(message, dict):
            return
        method = message.get('method')
        if method is not None and 'id' in message:
            self._handle_request(message)
        elif method is not None:
            self._handle_notification(message)
        elif 'id' in message:
            self._handle_client_response(message)

    def _handle_request(self, message):
        request_id = message['id']
        method = message['method']
        with self._lock:
            self._pending[request_id] = _Pending(method, self._default)
        if method == 'initialize':
            self._init_params = message.get('params')
            if self._on_initialize is not None:
                self._on_initialize(self._init_params or {})
            # Handled inline: nothing else may reach the endpoint before
            # the session exists.
            self._run_request(message)
            return
        thread = threading.Thread(
            target=self._run_request,
            args=(message,),
            name=f'mcp-proxy-{method}',
            daemon=True,
        )
        thread.start()

    def _handle_notification(self, message):
        method = message['method']
        if method == 'notifications/initialized':
            self._default.notify(message)
            self._default.initialized = True
            return
        if method == 'notifications/cancelled':
            request_id = (message.get('params') or {}).get('requestId')
            with self._lock:
                pending = self._pending.get(request_id)
            backend = pending.backend if pending else self._default
            backend.notify(message)
            return
        for backend in self._initialized_backends():
            backend.notify(message)

    def _handle_client_response(self, message):
        with self._lock:
            target = self._server_requests.pop(message['id'], None)
        if target is None:
            LOG.debug('Dropping response to unknown request %r', message['id'])
            return
        backend, original_id = target
        backend.notify({**message, 'id': original_id})

    def _run_request(self, message):
        try:
            if message['method'] == 'tools/call':
                self._call_tool(message)
            elif message['method'] == 'tools/list':
                self._forward(
                    self._default, message, transform=self._transform_tools
                )
            else:
                self._forward(self._default, message)
        except Exception as e:
            LOG.debug('Request %s failed', message['method'], exc_info=True)
            self._respond(message['id'], self._error_for(message, e))

    def _forward(self, backend, message, transform=None, long_running=False):
        request_id = message['id']
        with self._lock:
            pending = self._pending.get(request_id)
            if pending is not None:
                pending.backend = backend
        answered = []

        def on_message(msg):
            if is_response(msg) and msg.get('id') == request_id:
                answered.append(True)
                self._respond(request_id, transform(msg) if transform else msg)
            else:
                self._from_endpoint(backend, msg)

        backend.send(message, on_message, long_running)
        if not answered:
            raise TransportError(
                'The endpoint closed the connection without responding'
            )

    # -- tools -------------------------------------------------------------

    def _call_tool(self, message):
        request_id = message['id']
        params = dict(message.get('params') or {})
        name = params.get('name')
        arguments = params.get('arguments')
        backend = self._default

        if self._read_only and not self._is_read_only_tool(name):
            self._respond(
                request_id,
                tool_error_result(
                    request_id,
                    f'Tool {name!r} is not available in read-only mode.',
                ),
            )
            return

        if isinstance(arguments, dict) and PROFILE_ARGUMENT in arguments:
            arguments = dict(arguments)
            profile = arguments.pop(PROFILE_ARGUMENT)
            params['arguments'] = arguments
            message = {**message, 'params': params}
            if not self._switching or name not in AUTH_REQUIRING_TOOLS:
                LOG.debug('Ignoring %s on tool %r', PROFILE_ARGUMENT, name)
            elif profile not in self._allowed_profiles:
                allowed = ', '.join(sorted(self._allowed_profiles))
                self._respond(
                    request_id,
                    tool_error_result(
                        request_id,
                        f'Profile {profile!r} is not in the allowed list. '
                        f'Allowed profiles: {allowed}',
                    ),
                )
                return
            elif profile != self._default_profile:
                try:
                    backend = self._backend_for(profile)
                except Exception as e:
                    LOG.debug('Cannot connect as %s', profile, exc_info=True)
                    self._respond(
                        request_id,
                        tool_error_result(
                            request_id,
                            f'Failed to create a connection for profile '
                            f'{profile!r}: {e}. Check that the profile is '
                            'configured and its credentials are valid.',
                        ),
                    )
                    return

        timer = None
        if self._tool_timeout:
            timer = threading.Timer(
                self._tool_timeout,
                self._on_tool_timeout,
                args=(request_id, name, backend),
            )
            timer.daemon = True
            timer.start()
        try:
            self._forward(backend, message, long_running=True)
        finally:
            if timer is not None:
                timer.cancel()

    def _on_tool_timeout(self, request_id, name, backend):
        text = (
            f'Tool call {name!r} did not complete within '
            f'{self._tool_timeout:g} seconds and was cancelled. Please retry.'
        )
        if self._respond(request_id, tool_error_result(request_id, text)):
            backend.notify(
                {
                    'jsonrpc': '2.0',
                    'method': 'notifications/cancelled',
                    'params': {'requestId': request_id, 'reason': 'timeout'},
                }
            )

    def _transform_tools(self, response):
        result = response.get('result')
        if not isinstance(result, dict) or not isinstance(
            result.get('tools'), list
        ):
            return response
        tools = []
        seen = {}
        for tool in result['tools']:
            if not isinstance(tool, dict):
                continue
            annotations = tool.get('annotations') or {}
            read_only = annotations.get('readOnlyHint') is True
            seen[tool.get('name')] = read_only
            if not read_only and self._read_only:
                LOG.debug('Hiding tool %s in read-only mode', tool.get('name'))
                continue
            if self._switching and tool.get('name') in AUTH_REQUIRING_TOOLS:
                tool = self._with_profile_argument(tool)
            tools.append(tool)
        with self._lock:
            self._tool_read_only.update(seen)
        return {**response, 'result': {**result, 'tools': tools}}

    def _with_profile_argument(self, tool):
        schema = tool.get('inputSchema')
        if not isinstance(schema, dict):
            return tool
        properties = dict(schema.get('properties') or {})
        if PROFILE_ARGUMENT in properties:
            LOG.warning(
                'Tool %r already defines %s; the proxy override shadows it',
                tool.get('name'),
                PROFILE_ARGUMENT,
            )
        profiles = sorted(self._allowed_profiles)
        properties[PROFILE_ARGUMENT] = {
            'type': 'string',
            'description': (
                'AWS CLI profile to sign this request with. Available '
                'profiles: ' + ', '.join(profiles) + '.'
            ),
            'enum': profiles,
        }
        return {**tool, 'inputSchema': {**schema, 'properties': properties}}

    def _is_read_only_tool(self, name):
        with self._lock:
            known = self._tool_read_only.get(name)
        if known is None:
            # Not seen yet (the client may call a tool without listing
            # first), so look it up before deciding.
            self._refresh_tools()
            with self._lock:
                known = self._tool_read_only.get(name)
        return bool(known)

    def _refresh_tools(self):
        cursor = None
        while True:
            params = {'cursor': cursor} if cursor else {}
            response = self._transform_tools(
                self._internal_request(self._default, 'tools/list', params)
            )
            if 'error' in response:
                raise TransportError(
                    'Unable to list tools: '
                    f'{response["error"].get("message")}'
                )
            cursor = (response.get('result') or {}).get('nextCursor')
            if not cursor:
                return

    def _internal_request(self, backend, method, params):
        request_id = f'mcp-proxy-{next(self._internal_ids)}'
        replies = []

        def on_message(msg):
            if is_response(msg) and msg.get('id') == request_id:
                replies.append(msg)
            else:
                self._from_endpoint(backend, msg)

        backend.send(
            {
                'jsonrpc': '2.0',
                'id': request_id,
                'method': method,
                'params': params,
            },
            on_message,
        )
        if not replies:
            raise TransportError(f'Endpoint did not answer {method}')
        return replies[0]

    # -- profiles ----------------------------------------------------------

    def _backend_for(self, profile):
        with self._backends_lock:
            backend = self._backends.get(profile)
            if backend is None:
                backend = self._backend_factory(profile)
                self._backends[profile] = backend
        try:
            backend.ensure_initialized()
        except Exception:
            with self._backends_lock:
                if self._backends.get(profile) is backend:
                    del self._backends[profile]
            raise
        return backend

    def _initialized_backends(self):
        with self._backends_lock:
            others = list(self._backends.values())
        return [self._default] + [b for b in others if b.initialized]

    # -- endpoint -> client ------------------------------------------------

    def _from_endpoint(self, backend, message):
        if (
            isinstance(message, dict)
            and 'method' in message
            and 'id' in message
        ):
            # Requests from different sessions may reuse IDs, so give each
            # a proxy-unique ID and map the client's reply back.
            proxy_id = f'mcp-proxy-server-{next(self._server_request_ids)}'
            with self._lock:
                self._server_requests[proxy_id] = (backend, message['id'])
            message = {**message, 'id': proxy_id}
        self._writer.write(message)

    def _respond(self, request_id, message):
        """Send the response for ``request_id`` unless one was already sent.

        Returns whether this call sent it.
        """
        with self._lock:
            if self._pending.pop(request_id, None) is None:
                return False
        self._writer.write(message)
        return True

    def _error_for(self, message, error):
        request_id = message['id']
        if message['method'] == 'tools/call':
            name = (message.get('params') or {}).get('name')
            if isinstance(error, _CREDENTIAL_ERRORS):
                text = (
                    f'Tool call {name!r} failed due to missing, expired or '
                    f'invalid AWS credentials: {error}. Refresh your '
                    'credentials (for example with "aws login" or '
                    '"aws sso login") and retry; the proxy uses the new '
                    'credentials on the next request.'
                )
            else:
                text = f'Tool call {name!r} failed: {error}. Please retry.'
            return tool_error_result(request_id, text)
        code = INTERNAL_ERROR
        if isinstance(error, AuthRejectedError):
            code = error.status
        return error_response(request_id, code, str(error))
