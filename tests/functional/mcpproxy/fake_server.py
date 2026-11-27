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
"""A minimal SigV4 verifying MCP Streamable HTTP server for tests."""

import itertools
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

TOOLS = [
    {
        'name': 'aws___call_aws',
        'description': 'Run an AWS CLI command',
        'inputSchema': {
            'type': 'object',
            'properties': {'cli_command': {'type': 'string'}},
        },
        'annotations': {'readOnlyHint': False},
    },
    {
        'name': 'aws___search_documentation',
        'description': 'Search AWS documentation',
        'inputSchema': {
            'type': 'object',
            'properties': {'query': {'type': 'string'}},
        },
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'slow',
        'description': 'Takes a while',
        'inputSchema': {'type': 'object', 'properties': {}},
        'annotations': {'readOnlyHint': True},
    },
]


class FakeMcpServer:
    def __init__(self, keys, service, region):
        # access key id -> secret key
        self.keys = keys
        self.service = service
        self.region = region
        self.requests = []
        self.deleted_sessions = []
        self.sessions = {}
        self.reject_next = 0
        self.expire_sessions = False
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(('127.0.0.1', 0), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )

    @property
    def url(self):
        return f'http://127.0.0.1:{self._server.server_port}/mcp'

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._server.shutdown()
        self._server.server_close()

    def verify(self, method, path, headers, body):
        """Return the access key that validly signed the request, or None."""
        auth = headers.get('Authorization', '')
        if not auth.startswith('AWS4-HMAC-SHA256 '):
            return None
        parts = dict(
            p.strip().split('=', 1)
            for p in auth[len('AWS4-HMAC-SHA256 ') :].split(',')
        )
        access_key, date, region, service, _ = parts['Credential'].split('/')
        secret = self.keys.get(access_key)
        if secret is None or region != self.region or service != self.service:
            return None
        signed = parts['SignedHeaders'].split(';')
        lowered = {k.lower(): v for k, v in headers.items()}
        request = AWSRequest(
            method=method,
            url=f'http://{lowered["host"]}{path}',
            data=body,
            headers={h: lowered[h] for h in signed},
        )
        request.context['timestamp'] = lowered['x-amz-date']
        signer = SigV4Auth(
            Credentials(
                access_key, secret, lowered.get('x-amz-security-token')
            ),
            service,
            region,
        )
        canonical = signer.canonical_request(request)
        expected = signer.signature(
            signer.string_to_sign(request, canonical), request
        )
        return access_key if expected == parts['Signature'] else None

    def _handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _read_body(self):
                length = int(self.headers.get('Content-Length') or 0)
                return self.rfile.read(length) if length else b''

            def _send_json(self, status, payload, headers=None):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _send_status(self, status, text=''):
                data = text.encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _send_sse(self, messages, delay=0):
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                for message in messages:
                    if delay:
                        time.sleep(delay)
                    event = f'event: message\ndata: {json.dumps(message)}\n\n'
                    chunk = event.encode()
                    self.wfile.write(b'%x\r\n%s\r\n' % (len(chunk), chunk))
                    self.wfile.flush()
                self.wfile.write(b'0\r\n\r\n')

            def do_DELETE(self):
                server.deleted_sessions.append(
                    self.headers.get('Mcp-Session-Id')
                )
                self._send_status(200)

            def do_POST(self):
                body = self._read_body()
                key = server.verify('POST', self.path, self.headers, body)
                message = json.loads(body)
                with server._lock:
                    server.requests.append(
                        {
                            'key': key,
                            'message': message,
                            'headers': dict(self.headers),
                        }
                    )
                    reject = server.reject_next > 0
                    if reject:
                        server.reject_next -= 1
                if key is None or reject:
                    self._send_status(403, '{"message":"bad signature"}')
                    return
                method = message.get('method')
                session = self.headers.get('Mcp-Session-Id')
                if method == 'initialize':
                    session = f'session-{next(server._ids)}'
                    server.sessions[session] = key
                    self._send_json(
                        200,
                        {
                            'jsonrpc': '2.0',
                            'id': message['id'],
                            'result': {
                                'protocolVersion': '2025-06-18',
                                'capabilities': {'tools': {}},
                                'serverInfo': {'name': 'fake', 'version': '1'},
                                'instructions': 'fake instructions',
                            },
                        },
                        {'Mcp-Session-Id': session},
                    )
                    return
                if session not in server.sessions or server.expire_sessions:
                    server.expire_sessions = False
                    server.sessions.pop(session, None)
                    self._send_status(404, 'session not found')
                    return
                if server.sessions[session] != key:
                    self._send_status(403, 'session belongs to another key')
                    return
                if 'id' not in message or 'method' not in message:
                    self._send_status(202)
                    return
                if method == 'tools/list':
                    self._send_json(
                        200,
                        {
                            'jsonrpc': '2.0',
                            'id': message['id'],
                            'result': {'tools': TOOLS},
                        },
                    )
                    return
                if method == 'tools/call':
                    params = message['params']
                    log = {
                        'jsonrpc': '2.0',
                        'method': 'notifications/message',
                        'params': {'level': 'info', 'data': 'working'},
                    }
                    result = {
                        'jsonrpc': '2.0',
                        'id': message['id'],
                        'result': {
                            'content': [
                                {
                                    'type': 'text',
                                    'text': json.dumps(
                                        {
                                            'key': key,
                                            'name': params['name'],
                                            'arguments': params.get(
                                                'arguments'
                                            ),
                                            'meta': params.get('_meta'),
                                        }
                                    ),
                                }
                            ],
                            'isError': False,
                        },
                    }
                    delay = 3 if params['name'] == 'slow' else 0
                    self._send_sse([log, result], delay=delay)
                    return
                self._send_json(
                    200,
                    {
                        'jsonrpc': '2.0',
                        'id': message['id'],
                        'error': {'code': -32601, 'message': 'not found'},
                    },
                )

        return Handler
