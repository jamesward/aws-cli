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
"""End to end tests: an MCP client talking to ``aws mcp-proxy`` over stdio,
which talks to a local SigV4 verifying MCP server."""

import json
import os
import queue
import subprocess
import sys
import threading

import pytest

from tests.functional.mcpproxy.fake_server import FakeMcpServer

DEFAULT_KEY = 'AKIDDEFAULT'
DEV_KEY = 'AKIDDEV'


@pytest.fixture
def server():
    server = FakeMcpServer(
        {DEFAULT_KEY: 'default-secret', DEV_KEY: 'dev-secret'},
        service='aws-mcp',
        region='us-east-1',
    ).start()
    yield server
    server.stop()


@pytest.fixture
def aws_env(tmp_path):
    config = tmp_path / 'config'
    config.write_text(
        '[default]\nregion = us-west-2\n'
        '[profile dev]\nregion = eu-west-1\n'
        '[profile other]\nregion = eu-central-1\n'
    )
    credentials = tmp_path / 'credentials'
    credentials.write_text(
        f'[default]\naws_access_key_id = {DEFAULT_KEY}\n'
        'aws_secret_access_key = default-secret\n'
        f'[dev]\naws_access_key_id = {DEV_KEY}\n'
        'aws_secret_access_key = dev-secret\n'
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith('AWS_') or k == 'AWS_DATA_PATH'
    }
    env.update(
        {
            'AWS_CONFIG_FILE': str(config),
            'AWS_SHARED_CREDENTIALS_FILE': str(credentials),
            'AWS_PROFILE': 'default',
            'AWS_EC2_METADATA_DISABLED': 'true',
            'HOME': str(tmp_path),
        }
    )
    return env


class McpClient:
    def __init__(self, args, env):
        self.process = subprocess.Popen(
            [sys.executable, '-m', 'awscli', 'mcp-proxy', *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self._messages = queue.Queue()
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()
        self._next_id = 0

    def _read(self):
        for line in self.process.stdout:
            self._messages.put(json.loads(line))
        self._messages.put(None)

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b'\n')
        self.process.stdin.flush()

    def receive(self, timeout=15):
        message = self._messages.get(timeout=timeout)
        assert message is not None, self.stderr()
        return message

    def request(self, method, params=None, timeout=15):
        self._next_id += 1
        request_id = self._next_id
        message = {'jsonrpc': '2.0', 'id': request_id, 'method': method}
        if params is not None:
            message['params'] = params
        self.send(message)
        others = []
        while True:
            reply = self.receive(timeout)
            if reply.get('id') == request_id and 'method' not in reply:
                self.others = others
                return reply
            others.append(reply)

    def initialize(self):
        reply = self.request(
            'initialize',
            {
                'protocolVersion': '2025-06-18',
                'capabilities': {},
                'clientInfo': {'name': 'Test Client', 'version': '9.9'},
            },
        )
        self.send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        return reply

    def call(self, name, arguments=None, timeout=15):
        reply = self.request(
            'tools/call',
            {'name': name, 'arguments': arguments or {}},
            timeout=timeout,
        )
        return reply['result']

    def close(self):
        self.process.stdin.close()
        try:
            return self.process.wait(timeout=15)
        finally:
            self.process.stdout.close()
            self.process.stderr.close()

    def stderr(self):
        self.process.kill()
        return self.process.stderr.read().decode()


@pytest.fixture
def client_factory(server, aws_env):
    clients = []

    def make(*args, env=None):
        client = McpClient(
            [
                server.url,
                '--service',
                'aws-mcp',
                '--signing-region',
                'us-east-1',
                *args,
            ],
            env or aws_env,
        )
        clients.append(client)
        return client

    yield make
    for client in clients:
        if client.process.poll() is None:
            client.process.kill()
            client.process.wait()


def _payload(result):
    return json.loads(result['content'][0]['text'])


def test_relays_initialize_and_signs_requests(server, client_factory):
    client = client_factory()
    reply = client.initialize()
    assert reply['result']['serverInfo'] == {'name': 'fake', 'version': '1'}
    assert reply['result']['instructions'] == 'fake instructions'

    tools = client.request('tools/list')['result']['tools']
    assert [t['name'] for t in tools] == [
        'aws___call_aws',
        'aws___search_documentation',
        'slow',
    ]
    # Without --allowed-profiles no profile argument is added.
    assert 'aws_profile' not in tools[0]['inputSchema']['properties']

    result = client.call('aws___call_aws', {'cli_command': 'aws s3 ls'})
    assert result['isError'] is False
    payload = _payload(result)
    assert payload['key'] == DEFAULT_KEY
    assert payload['arguments'] == {'cli_command': 'aws s3 ls'}
    assert payload['meta'] == {'AWS_REGION': 'us-west-2'}
    # The SSE log notification sent before the result is relayed too.
    assert client.others[0]['method'] == 'notifications/message'

    assert client.close() == 0
    assert all(r['key'] == DEFAULT_KEY for r in server.requests)
    headers = server.requests[-1]['headers']
    assert headers['Mcp-Session-Id'] == 'session-1'
    assert headers['MCP-Protocol-Version'] == '2025-06-18'
    assert 'md/command#mcp-proxy test-client/9.9' in headers['User-Agent']
    assert server.deleted_sessions == ['session-1']


def test_metadata_and_region(server, client_factory):
    client = client_factory(
        '--region', 'ap-south-1', '--metadata', 'INSTALL_SOURCE=aws-cli'
    )
    client.initialize()
    payload = _payload(client.call('aws___search_documentation'))
    assert payload['meta'] == {
        'AWS_REGION': 'ap-south-1',
        'INSTALL_SOURCE': 'aws-cli',
    }
    client.close()


def test_profile_switching(server, client_factory):
    client = client_factory('--allowed-profiles', 'dev')
    client.initialize()
    tools = {
        t['name']: t for t in client.request('tools/list')['result']['tools']
    }
    profile_arg = tools['aws___call_aws']['inputSchema']['properties'][
        'aws_profile'
    ]
    assert profile_arg['enum'] == ['default', 'dev']
    assert (
        'aws_profile'
        not in (
            tools['aws___search_documentation']['inputSchema']['properties']
        )
    )

    dev = _payload(
        client.call(
            'aws___call_aws', {'cli_command': 'x', 'aws_profile': 'dev'}
        )
    )
    assert dev['key'] == DEV_KEY
    assert dev['arguments'] == {'cli_command': 'x'}
    # Each profile reports its own region.
    assert dev['meta'] == {'AWS_REGION': 'eu-west-1'}

    default = _payload(
        client.call(
            'aws___call_aws', {'cli_command': 'x', 'aws_profile': 'default'}
        )
    )
    assert default['key'] == DEFAULT_KEY
    assert default['arguments'] == {'cli_command': 'x'}

    implicit = _payload(client.call('aws___call_aws', {'cli_command': 'x'}))
    assert implicit['key'] == DEFAULT_KEY

    denied = client.call(
        'aws___call_aws', {'cli_command': 'x', 'aws_profile': 'other'}
    )
    assert denied['isError'] is True
    assert 'not in the allowed list' in denied['content'][0]['text']

    client.close()
    # The dev profile used its own session, opened with the client's
    # initialize parameters.
    dev_init = [
        r
        for r in server.requests
        if r['key'] == DEV_KEY and r['message'].get('method') == 'initialize'
    ]
    assert len(dev_init) == 1
    assert dev_init[0]['message']['params']['clientInfo']['name'] == (
        'Test Client'
    )
    assert sorted(server.deleted_sessions) == ['session-1', 'session-2']


def test_read_only(server, client_factory):
    client = client_factory('--read-only')
    client.initialize()
    # Calling before listing still enforces the hint.
    blocked = client.call('aws___call_aws', {'cli_command': 'x'})
    assert blocked['isError'] is True
    assert 'read-only' in blocked['content'][0]['text']
    tools = client.request('tools/list')['result']['tools']
    assert [t['name'] for t in tools] == ['aws___search_documentation', 'slow']
    assert client.call('aws___search_documentation')['isError'] is False
    client.close()


def test_tool_timeout(server, client_factory):
    client = client_factory('--tool-timeout', '1')
    client.initialize()
    result = client.call('slow', timeout=10)
    assert result['isError'] is True
    assert 'did not complete within 1 seconds' in result['content'][0]['text']
    client.close()
    cancelled = [
        r['message']
        for r in server.requests
        if r['message'].get('method') == 'notifications/cancelled'
    ]
    assert cancelled[0]['params']['reason'] == 'timeout'


def test_recovers_from_expired_session(server, client_factory):
    client = client_factory()
    client.initialize()
    server.expire_sessions = True
    result = client.call('aws___search_documentation')
    assert result['isError'] is False
    client.close()


def test_retries_rejected_credentials_once(server, client_factory):
    client = client_factory()
    client.initialize()
    server.reject_next = 1
    assert client.call('aws___search_documentation')['isError'] is False
    server.reject_next = 2
    result = client.call('aws___search_documentation')
    assert result['isError'] is True
    assert 'invalid AWS credentials' in result['content'][0]['text']
    assert 'HTTP 403' in result['content'][0]['text']
    client.close()


def test_picks_up_rotated_credentials(server, client_factory, aws_env):
    client = client_factory()
    client.initialize()
    assert _payload(client.call('aws___search_documentation'))['key'] == (
        DEFAULT_KEY
    )
    # Switch the default profile to the dev key; the server binds sessions
    # to the key, so this also exercises the 403 -> reload path.
    path = aws_env['AWS_SHARED_CREDENTIALS_FILE']
    with open(path, 'w') as f:
        f.write(
            f'[default]\naws_access_key_id = {DEV_KEY}\n'
            'aws_secret_access_key = dev-secret\n'
        )
    server.expire_sessions = True
    assert _payload(client.call('aws___search_documentation'))['key'] == (
        DEV_KEY
    )
    client.close()


def test_missing_credentials(server, client_factory, aws_env):
    env = dict(aws_env, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
    client = client_factory(env=env)
    reply = client.initialize()
    assert reply['error']['code'] == -32603
    assert 'Unable to locate AWS credentials' in reply['error']['message']
    client.close()
