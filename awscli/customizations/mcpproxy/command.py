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
import functools
import logging
import os
import sys

from botocore.httpsession import URLLib3Session
from botocore.utils import get_environ_proxies

from awscli.customizations.commands import BasicCommand
from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.mcpproxy.auth import (
    RESERVED_HEADERS,
    ProfileCredentials,
    RequestSigner,
    create_session,
)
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
from awscli.customizations.mcpproxy.transport import StreamableHttpClient

LOG = logging.getLogger(__name__)

# Space separated profiles; the first is the default. Kept for parity with
# the standalone proxy so existing agent configurations keep working.
PROFILES_ENV_VAR = 'AWS_MCP_PROXY_PROFILES'

DEFAULT_TOOL_TIMEOUT = 300

DESCRIPTION = (
    'Runs a local Model Context Protocol (MCP) server over stdio that '
    'forwards every message to a remote MCP endpoint over Streamable HTTP, '
    'signing each request with AWS Signature Version 4.\n\n'
    'Configure it as the command of an MCP server in your agent to connect '
    'the agent to SigV4 protected MCP servers such as the AWS MCP Server '
    'or Amazon Bedrock AgentCore gateways. Credentials, region, proxy and '
    'TLS settings come from the same configuration as every other AWS CLI '
    'command, including ``--profile``, ``--region``, ``--ca-bundle``, '
    '``--no-verify-ssl``, ``--cli-connect-timeout`` and '
    '``--cli-read-timeout``.\n\n'
    'Use ``--allowed-profiles`` to let the agent choose, per tool call, '
    'which profile signs requests made by the AWS MCP Server tools that act '
    'on your AWS resources. Those tools gain an optional ``aws_profile`` '
    'argument, and each profile uses its own session with the endpoint.\n\n'
    'stdout is reserved for MCP messages; diagnostics are written to '
    'stderr (use ``--debug`` for detailed logs).'
)

EXAMPLES = """\
**To connect an agent to the AWS MCP Server**

Use the following as the MCP server command in your agent's configuration::

    aws mcp-proxy https://aws-mcp.us-east-1.api.aws/mcp

**To let the agent switch between profiles**

The profile from ``--profile`` (or ``AWS_PROFILE``) is the default; the
agent may select ``dev`` or ``staging`` per tool call::

    aws mcp-proxy https://aws-mcp.us-east-1.api.aws/mcp \\
        --profile prod --allowed-profiles dev staging

**To expose only read-only tools**

::

    aws mcp-proxy https://aws-mcp.us-east-1.api.aws/mcp --read-only

**To connect to an Amazon Bedrock AgentCore gateway**

The signing name and region are inferred from the URL::

    aws mcp-proxy \\
        https://my-gateway-id.gateway.bedrock-agentcore.us-west-2.amazonaws.com/mcp
"""


def _parse_key_values(option, items):
    values = {}
    for item in items or []:
        key, sep, value = item.partition('=')
        if not sep or not key:
            raise ParamValidationError(
                f'{option} values must be in KEY=VALUE format, got: {item}'
            )
        values[key] = value
    return values


def _looks_like_url(value):
    return '://' in value and '=' not in value.split('://', 1)[0]


class McpProxyCommand(BasicCommand):
    NAME = 'mcp-proxy'
    DESCRIPTION = DESCRIPTION
    EXAMPLES = EXAMPLES
    SYNOPSIS = (
        'aws mcp-proxy <endpoint> [--service <value>] '
        '[--signing-region <value>] [--allowed-profiles <value> ...] '
        '[--metadata <KEY=VALUE> ...] [--header <KEY=VALUE> ...] '
        '[--read-only] [--tool-timeout <value>] [--skip-auth] '
        '[--disable-telemetry]'
    )
    ARG_TABLE = [
        {
            'name': 'endpoint',
            'positional_arg': True,
            'nargs': '?',
            'no_paramfile': True,
            'synopsis': '<endpoint>',
            'help_text': 'URL of the SigV4 protected MCP endpoint.',
        },
        {
            'name': 'service',
            'no_paramfile': True,
            'help_text': (
                'Service signing name used for SigV4. Inferred from the '
                'endpoint host name when omitted.'
            ),
        },
        {
            'name': 'signing-region',
            'no_paramfile': True,
            'help_text': (
                'Region used for the SigV4 signature. Defaults to the '
                'region in the endpoint host name, then the configured '
                'region. The configured region (``--region``) is instead '
                'sent to the endpoint as ``AWS_REGION`` metadata.'
            ),
        },
        {
            'name': 'allowed-profiles',
            'nargs': '+',
            'no_paramfile': True,
            'help_text': (
                'Additional profiles the agent may select per tool call '
                'through the ``aws_profile`` argument. The default profile '
                'is the one set with ``--profile`` or ``AWS_PROFILE``. '
                f'``{PROFILES_ENV_VAR}`` (space separated, first is the '
                'default) overrides both.'
            ),
        },
        {
            'name': 'metadata',
            'nargs': '+',
            'no_paramfile': True,
            'help_text': (
                'KEY=VALUE pairs added to the ``_meta`` field of every MCP '
                'request. ``AWS_REGION`` defaults to the configured region.'
            ),
        },
        {
            'name': 'header',
            'nargs': '+',
            'no_paramfile': True,
            'help_text': (
                'KEY=VALUE HTTP headers sent with every request and covered '
                'by the signature. Values are redacted from debug logs.'
            ),
        },
        {
            'name': 'read-only',
            'action': 'store_true',
            'help_text': (
                'Only expose tools the endpoint annotates with '
                '``readOnlyHint``, and reject calls to any other tool.'
            ),
        },
        {
            'name': 'tool-timeout',
            'cli_type_name': 'integer',
            'help_text': (
                'Seconds a tool call may run before the proxy cancels it and '
                'returns an error to the agent. 0 disables the limit. '
                f'Defaults to {DEFAULT_TOOL_TIMEOUT}.'
            ),
        },
        {
            'name': 'skip-auth',
            'action': 'store_true',
            'help_text': (
                'Send requests unsigned when no credentials are found '
                'instead of failing.'
            ),
        },
        {
            'name': 'disable-telemetry',
            'action': 'store_true',
            'help_text': (
                "Do not include the MCP client's name and version in the "
                'User-Agent header.'
            ),
        },
    ]

    def _run_main(self, parsed_args, parsed_globals):
        options = self._resolve_options(parsed_args, parsed_globals)
        relay = self._create_relay(options)
        reader, writer = self._claim_stdio()
        relay.set_writer(MessageWriter(writer))
        LOG.debug(
            'mcp-proxy relaying to %s as %s/%s, profile=%s, allowed=%s',
            options['endpoint'],
            options['service'],
            options['signing_region'],
            options['default_profile'],
            options['allowed_profiles'],
        )
        relay.run(reader)
        return 0

    def _resolve_options(self, parsed_args, parsed_globals):
        endpoint = parsed_args.endpoint
        metadata_items = list(parsed_args.metadata or [])
        header_items = list(parsed_args.header or [])
        if endpoint is None:
            # A trailing endpoint is swallowed by a preceding multi-value
            # option, so take it back.
            for items in (
                metadata_items,
                header_items,
                parsed_args.allowed_profiles or [],
            ):
                if items and _looks_like_url(items[-1]):
                    endpoint = items.pop()
                    break
        if endpoint is None:
            raise ParamValidationError(
                'the following arguments are required: endpoint'
            )
        try:
            validate_endpoint_url(endpoint)
        except InvalidEndpointError as e:
            raise ParamValidationError(str(e))

        headers = _parse_key_values('--header', header_items)
        reserved = sorted(h for h in headers if h.lower() in RESERVED_HEADERS)
        if reserved:
            raise ParamValidationError(
                f'--header cannot set {", ".join(reserved)}: these headers '
                'are set by SigV4 signing.'
            )
        metadata = _parse_key_values('--metadata', metadata_items)

        inferred_service, endpoint_region = infer_signing_scope(endpoint)
        service = parsed_args.service or inferred_service
        if not service:
            raise ParamValidationError(
                f'Unable to infer the signing name from {endpoint}; '
                'specify --service.'
            )
        configured_region = self._session.get_config_variable('region')
        signing_region = (
            parsed_args.signing_region or endpoint_region or configured_region
        )
        if not signing_region:
            raise ParamValidationError(
                f'Unable to infer the signing region from {endpoint}; '
                'specify --signing-region or configure a region.'
            )

        env_profiles = os.environ.get(PROFILES_ENV_VAR, '').split()
        if env_profiles:
            default_profile = env_profiles[0]
            allowed = env_profiles + list(parsed_args.allowed_profiles or [])
        else:
            default_profile = self._session.get_config_variable('profile')
            allowed = [default_profile] if default_profile else []
            allowed += list(parsed_args.allowed_profiles or [])
        if parsed_args.allowed_profiles and not default_profile:
            raise ParamValidationError(
                '--allowed-profiles requires a default profile; set one with '
                '--profile or AWS_PROFILE.'
            )
        available = set(self._session.available_profiles)
        unknown = [p for p in allowed if p not in available]
        if unknown:
            raise ParamValidationError(
                f'Profiles not found in the AWS config: {", ".join(unknown)}'
            )

        tool_timeout = parsed_args.tool_timeout
        if tool_timeout is None:
            tool_timeout = DEFAULT_TOOL_TIMEOUT
        if tool_timeout < 0:
            raise ParamValidationError('--tool-timeout must be >= 0')

        return {
            'endpoint': endpoint,
            'service': service,
            'signing_region': signing_region,
            # Region the endpoint should operate in, following the CLI's
            # region chain (including --region).
            'region': configured_region or endpoint_region or signing_region,
            'endpoint_region': endpoint_region or signing_region,
            'metadata': metadata,
            'headers': headers,
            'default_profile': default_profile,
            'allowed_profiles': list(dict.fromkeys(allowed)),
            'read_only': parsed_args.read_only,
            'tool_timeout': tool_timeout or None,
            'skip_auth': parsed_args.skip_auth,
            'disable_telemetry': parsed_args.disable_telemetry,
            'verify': self._resolve_verify(parsed_globals),
            'connect_timeout': getattr(parsed_globals, 'connect_timeout', 60),
            'read_timeout': getattr(parsed_globals, 'read_timeout', 60),
        }

    def _resolve_verify(self, parsed_globals):
        verify = getattr(parsed_globals, 'verify_ssl', None)
        if verify is None:
            verify = self._session.get_config_variable('ca_bundle')
        if verify is None:
            return True
        return verify

    def _create_relay(self, options):
        endpoint = options['endpoint']
        proxies = get_environ_proxies(endpoint)
        connect = options['connect_timeout']
        read = options['read_timeout']
        http = URLLib3Session(
            verify=options['verify'], proxies=proxies, timeout=(connect, read)
        )
        # Tool calls may legitimately stream nothing for a long time; let
        # --tool-timeout bound them rather than the socket read timeout.
        long_read = read
        if read is not None:
            long_read = (
                None
                if options['tool_timeout'] is None
                else max(read, options['tool_timeout'] + 5)
            )
        long_http = URLLib3Session(
            verify=options['verify'],
            proxies=proxies,
            timeout=(connect, long_read),
        )

        client_info = {}
        base_user_agent = self._session.user_agent()

        def user_agent():
            agent = f'{base_user_agent} md/command#mcp-proxy'
            name = client_info.get('name')
            if name and not options['disable_telemetry']:
                name = str(name).lower().replace(' ', '-').replace('/', '-')
                agent += f' {name}/{client_info.get("version", "unknown")}'
            return agent

        session_factory = functools.partial(
            create_session,
            user_agent_name=self._session.user_agent_name,
            user_agent_version=self._session.user_agent_version,
        )
        relay = None

        def make_backend(profile, region):
            credentials = ProfileCredentials(profile, session_factory)
            client = StreamableHttpClient(
                endpoint,
                RequestSigner(
                    credentials,
                    options['service'],
                    options['signing_region'],
                    skip_auth=options['skip_auth'],
                ),
                http,
                long_http_session=long_http,
                headers=options['headers'],
                sensitive_headers=options['headers'].keys(),
                user_agent=user_agent,
            )
            if region is None:
                region = (
                    credentials.region
                    or os.environ.get('AWS_REGION')
                    or options['endpoint_region']
                )
            metadata = {'AWS_REGION': region, **options['metadata']}
            return Backend(
                profile or 'default',
                client,
                credentials,
                metadata,
                lambda: relay.init_params(),
            )

        def on_initialize(params):
            info = params.get('clientInfo')
            if isinstance(info, dict):
                client_info.update(info)

        relay = StdioRelay(
            default_backend=make_backend(
                options['default_profile'], options['region']
            ),
            backend_factory=lambda profile: make_backend(profile, None),
            default_profile=options['default_profile'],
            allowed_profiles=options['allowed_profiles'],
            read_only=options['read_only'],
            tool_timeout=options['tool_timeout'],
            on_initialize=on_initialize,
        )
        return relay

    def _claim_stdio(self):
        """Take exclusive ownership of the process's stdin and stdout.

        The MCP stream moves to private, non-inheritable descriptors, and
        descriptors 0 and 1 are pointed at the null device and stderr. Child
        processes (``credential_process``, SSO and ``aws login`` helpers)
        therefore cannot read the MCP stream, which hangs on Windows, and
        nothing that prints can corrupt the messages sent to the client.
        """
        sys.stdout.flush()
        reader = os.fdopen(os.dup(0), 'rb')
        writer = os.fdopen(os.dup(1), 'wb')
        devnull = os.open(os.devnull, os.O_RDONLY)
        try:
            os.dup2(devnull, 0)
        finally:
            os.close(devnull)
        os.dup2(2, 1)
        return reader, writer
