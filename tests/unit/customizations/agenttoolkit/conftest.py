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
from unittest.mock import patch

import pytest

from awscli.customizations.agenttoolkit import agents, state

FAKE_AWS_CLI = '/opt/aws-cli/bin/aws'


@pytest.fixture(autouse=True)
def _isolate_agent_toolkit_home(tmp_path_factory):
    # Keep tests from writing state or lock files under the real ~/.aws.
    home = tmp_path_factory.mktemp('agent-toolkit-home')
    with patch.object(state, 'STATE_PATH', str(home / 'state.json')):
        yield home


@pytest.fixture(autouse=True)
def _fixed_aws_cli_path():
    # The configured MCP command embeds the running CLI's path; pin it so
    # assertions do not depend on how the test suite was launched.
    with patch.object(
        agents, 'resolve_aws_cli_command', return_value=[FAKE_AWS_CLI]
    ):
        yield FAKE_AWS_CLI
