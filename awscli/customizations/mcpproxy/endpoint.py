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
"""Endpoint validation and SigV4 scope inference for ``aws mcp-proxy``."""

from urllib.parse import urlparse

_LOCAL_HOSTS = ('localhost', '127.0.0.1', '::1')


class InvalidEndpointError(ValueError):
    pass


def validate_endpoint_url(endpoint):
    """Require HTTPS, except for plain HTTP to a loopback address.

    SigV4 headers carry a session token, so they must not travel over
    plaintext to anything but the local machine.
    """
    parsed = urlparse(endpoint)
    if parsed.scheme == 'https' and parsed.hostname:
        return
    if parsed.scheme == 'http' and parsed.hostname in _LOCAL_HOSTS:
        return
    if parsed.scheme == 'http':
        raise InvalidEndpointError(
            f"Invalid endpoint '{endpoint}': HTTP is only allowed for "
            "localhost. Use https:// so AWS credentials are not sent in "
            "plaintext."
        )
    raise InvalidEndpointError(
        f"Invalid endpoint '{endpoint}': expected an https:// URL."
    )


def infer_signing_scope(endpoint):
    """Return ``(service, region)`` inferred from an endpoint host name.

    Either value is an empty string when it cannot be inferred.
    """
    labels = (urlparse(endpoint).hostname or '').split('.')
    if (
        len(labels) >= 4
        and labels[-4] == 'bedrock-agentcore'
        and labels[-2:] == ['amazonaws', 'com']
    ):
        # <id>.gateway.bedrock-agentcore.<region>.amazonaws.com and
        # bedrock-agentcore.<region>.amazonaws.com (runtime).
        return 'bedrock-agentcore', labels[-3]
    if len(labels) == 4 and labels[-2:] == ['api', 'aws']:
        # <service>.<region>.api.aws
        return labels[0], labels[1]
    if (
        len(labels) == 6
        and labels[2] == 'lambda-web'
        and labels[-2:] == ['on', 'aws']
    ):
        # <domain-id>.<shard-id>.lambda-web.<region>.on.aws. The global
        # multi-region form needs SigV4a and is intentionally not matched.
        return 'lambda', labels[3]
    if labels and labels[0]:
        return labels[0], ''
    return '', ''
