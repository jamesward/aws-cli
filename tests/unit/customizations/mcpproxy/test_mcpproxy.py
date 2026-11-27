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
import io
from unittest import mock

import pytest

from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.mcpproxy.command import _parse_key_values
from awscli.customizations.mcpproxy.endpoint import (
    InvalidEndpointError,
    infer_signing_scope,
    validate_endpoint_url,
)
from awscli.customizations.mcpproxy.relay import (
    Backend,
    MessageWriter,
    StdioRelay,
)
from awscli.customizations.mcpproxy.transport import iter_sse_messages


@pytest.mark.parametrize(
    'url, expected',
    [
        ('https://aws-mcp.us-east-1.api.aws/mcp', ('aws-mcp', 'us-east-1')),
        (
            'https://gw-1.gateway.bedrock-agentcore.us-west-2.amazonaws.com/mcp',
            ('bedrock-agentcore', 'us-west-2'),
        ),
        (
            'https://bedrock-agentcore.eu-west-1.amazonaws.com/runtimes/x',
            ('bedrock-agentcore', 'eu-west-1'),
        ),
        (
            'https://d1.s1.lambda-web.ap-south-1.on.aws/mcp',
            ('lambda', 'ap-south-1'),
        ),
        ('https://d1.lambda-web.global.on.aws/mcp', ('d1', '')),
        ('https://example.com/mcp', ('example', '')),
    ],
)
def test_infer_signing_scope(url, expected):
    assert infer_signing_scope(url) == expected


@pytest.mark.parametrize(
    'url',
    ['https://example.com/mcp', 'http://localhost:8080/mcp', 'http://[::1]/'],
)
def test_validate_endpoint_accepts(url):
    validate_endpoint_url(url)


@pytest.mark.parametrize(
    'url', ['http://example.com/mcp', 'ftp://example.com', 'example.com']
)
def test_validate_endpoint_rejects(url):
    with pytest.raises(InvalidEndpointError):
        validate_endpoint_url(url)


def test_parse_key_values():
    assert _parse_key_values('--metadata', ['A=1', 'B=x=y']) == {
        'A': '1',
        'B': 'x=y',
    }
    with pytest.raises(ParamValidationError):
        _parse_key_values('--metadata', ['novalue'])


class FakeRaw:
    def __init__(self, chunks):
        self._chunks = chunks

    def stream(self, amt, decode_content=True):
        return iter(self._chunks)


def test_sse_parsing_handles_split_chunks_and_line_endings():
    chunks = [
        b': comment\r\nevent: message\r\ndata: {"a"',
        b':1}\r\n\r',
        b'\ndata: {"b":\ndata: 2}\n\n',
        b'event: other\ndata: {"c":3}\n\n',
        b'data: not json\n\ndata: {"d":4}',
    ]
    assert list(iter_sse_messages(FakeRaw(chunks))) == [
        {'a': 1},
        {'b': 2},
        {'d': 4},
    ]


def _backend(metadata):
    return Backend('default', mock.Mock(), mock.Mock(), metadata, dict)


def test_metadata_injection_keeps_existing_values():
    backend = _backend({'AWS_REGION': 'us-west-2', 'X': '1'})
    message = {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/call',
        'params': {'name': 't', '_meta': {'X': 'mine'}},
    }
    injected = backend._with_metadata(message)
    assert injected['params']['_meta'] == {
        'AWS_REGION': 'us-west-2',
        'X': 'mine',
    }
    # The original message is not modified.
    assert message['params']['_meta'] == {'X': 'mine'}


def test_metadata_injection_skips_messages_without_params():
    backend = _backend({'AWS_REGION': 'us-west-2'})
    message = {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}
    assert backend._with_metadata(message) is message


def test_server_requests_get_unique_ids_and_replies_are_routed_back():
    stream = io.BytesIO()
    default = mock.Mock()
    relay = StdioRelay(default, mock.Mock(), MessageWriter(stream))
    request = {'jsonrpc': '2.0', 'id': 7, 'method': 'elicitation/create'}
    relay._from_endpoint(default, request)
    relay._from_endpoint(default, request)
    lines = stream.getvalue().splitlines()
    assert b'"mcp-proxy-server-1"' in lines[0]
    assert b'"mcp-proxy-server-2"' in lines[1]

    relay.dispatch(
        {'jsonrpc': '2.0', 'id': 'mcp-proxy-server-2', 'result': {}}
    )
    default.notify.assert_called_once_with(
        {'jsonrpc': '2.0', 'id': 7, 'result': {}}
    )


def test_profile_switching_requires_named_default_and_another_profile():
    assert not StdioRelay(
        None, None, allowed_profiles=['a'], default_profile='a'
    )._switching
    assert not StdioRelay(None, None, allowed_profiles=['a', 'b'])._switching
    assert StdioRelay(
        None, None, allowed_profiles=['a', 'b'], default_profile='a'
    )._switching


def test_writer_survives_closed_stream():
    stream = mock.Mock()
    stream.write.side_effect = BrokenPipeError
    writer = MessageWriter(stream)
    writer.write({'a': 1})
    writer.write({'a': 2})
    assert writer.closed
    assert stream.write.call_count == 1
