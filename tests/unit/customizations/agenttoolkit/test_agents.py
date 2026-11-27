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
import json
import os
import subprocess
import sys
from unittest.mock import patch

import pytest

import awscli
from awscli.customizations.agenttoolkit.agents import (
    AGENT_CONFIGS,
    AWS_MCP_ENDPOINT,
    UNIVERSAL_ROW_ID,
    AgentConfig,
    DetectedAgent,
    McpConfigureAction,
    get_detected_agents,
    get_detected_real_agents,
    python_module_command,
)
from awscli.customizations.agenttoolkit.agents import (
    resolve_aws_cli_command as real_resolve_aws_cli_command,
)
from awscli.testutils import skip_if_windows
from tests.unit.customizations.agenttoolkit.conftest import FAKE_AWS_CLI
from tests.unit.customizations.agenttoolkit.utils import (
    make_config,
    make_skill,
)

PROXY_ARGS = [
    'mcp-proxy',
    AWS_MCP_ENDPOINT,
    '--metadata',
    'INSTALL_SOURCE=aws-cli',
]
EXPECTED_ENTRY = {'command': FAKE_AWS_CLI, 'args': PROXY_ARGS}


def test_detect_when_installed(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    config = make_config(tmp_path)
    agent = config.detect()
    assert isinstance(agent, DetectedAgent)
    assert agent.display_name == 'Test Agent'
    assert agent.base_dir == str(tmp_path / '.test-agent')


def test_detect_when_not_installed(tmp_path):
    config = make_config(tmp_path)
    assert config.detect() is None


def test_detect_env_override(tmp_path, monkeypatch):
    (tmp_path / '.test-agent').mkdir()
    override_dir = tmp_path / '.custom-location'
    override_dir.mkdir()
    config = make_config(
        tmp_path,
        detection_path_env_override='TEST_CONFIG_DIR',
    )
    monkeypatch.setenv('TEST_CONFIG_DIR', str(override_dir))
    agent = config.detect()
    assert agent.base_dir == str(override_dir)


def test_detect_env_override_falls_back(tmp_path, monkeypatch):
    (tmp_path / '.test-agent').mkdir()
    config = make_config(
        tmp_path,
        detection_path_env_override='TEST_CONFIG_DIR',
    )
    monkeypatch.setenv('TEST_CONFIG_DIR', str(tmp_path / 'nonexistent'))
    agent = config.detect()
    assert agent.base_dir == str(tmp_path / '.test-agent')


def test_get_installed_skills_finds_aws_skills(tmp_path):
    make_skill(tmp_path, '.test-agent', 'aws-serverless')
    make_skill(tmp_path, '.test-agent', 'aws-databases')
    config = make_config(tmp_path)
    agent = config.detect()
    skills = agent.get_installed_skills()
    assert len(skills) == 2
    assert skills[0].name == 'aws-databases'
    assert skills[0].agent.display_name == 'Test Agent'
    assert skills[1].name == 'aws-serverless'
    assert skills[1].path.endswith(os.path.join('aws-serverless', 'SKILL.md'))


def test_skills_path_override(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    override_dir = tmp_path / 'shared' / 'skills'
    config = make_config(
        tmp_path,
        skills_path_override=str(override_dir),
    )
    agent = config.detect()
    assert agent.skills_path == str(override_dir)


def test_universal_row_display_name_lists_consumers():
    from awscli.customizations.agenttoolkit.agents import AGENT_CONFIGS

    universal = next(c for c in AGENT_CONFIGS if c.id == 'universal')
    assert universal.detection_path == '~/.agents'
    for config in AGENT_CONFIGS:
        if config.skills_path_override and config.skills_path_override.rstrip(
            '/'
        ).endswith('.agents/skills'):
            assert config.display_name in universal.display_name


def test_get_installed_skills_excludes_unmarked(tmp_path):
    make_skill(tmp_path, '.test-agent', 'aws-installed', with_marker=True)
    make_skill(tmp_path, '.test-agent', 'hand-rolled', with_marker=False)
    config = make_config(tmp_path)
    skills = config.detect().get_installed_skills()
    names = [s.name for s in skills]
    assert names == ['aws-installed']


def test_get_installed_skills_empty(tmp_path):
    (tmp_path / '.test-agent' / 'skills').mkdir(parents=True)
    config = make_config(tmp_path)
    assert config.detect().get_installed_skills() == []


def test_get_detected_agents(tmp_path):
    (tmp_path / '.kiro').mkdir()
    test_configs = [
        AgentConfig(
            id='kiro',
            display_name='Kiro',
            detection_path=str(tmp_path / '.kiro'),
        ),
        AgentConfig(
            id='cursor',
            display_name='Cursor',
            detection_path=str(tmp_path / '.cursor'),
        ),
    ]
    detected = get_detected_agents(agent_configs=test_configs)
    assert len(detected) == 1
    assert detected[0].display_name == 'Kiro'


def test_get_detected_real_agents_excludes_universal_row(tmp_path):
    # Only the universal row detects (``~/.agents`` exists) but no real
    # per-agent directory does. The wizard would find nothing here, so the
    # hint must not treat this as an eligible detection.
    (tmp_path / '.agents').mkdir()
    test_configs = [
        AgentConfig(
            id='cursor',
            display_name='Cursor',
            detection_path=str(tmp_path / '.cursor'),
        ),
        AgentConfig(
            id=UNIVERSAL_ROW_ID,
            display_name='Universal',
            detection_path=str(tmp_path / '.agents'),
        ),
    ]
    assert get_detected_agents(agent_configs=test_configs)
    assert get_detected_real_agents(agent_configs=test_configs) == []


def test_mcp_config_path_honors_detection_env_override(tmp_path, monkeypatch):
    (tmp_path / '.test-agent').mkdir()
    override_dir = tmp_path / '.custom-location'
    override_dir.mkdir()
    config = make_config(
        tmp_path,
        detection_path_env_override='TEST_CONFIG_DIR',
        mcp_config_path='~/.test-agent.json',
    )
    monkeypatch.setenv('TEST_CONFIG_DIR', str(override_dir))
    agent = config.detect()
    assert agent.mcp_config_file == str(override_dir / '.test-agent.json')


def test_mcp_config_path_falls_back_when_env_override_dir_missing(
    tmp_path, monkeypatch
):
    (tmp_path / '.test-agent').mkdir()
    config = make_config(
        tmp_path,
        detection_path_env_override='TEST_CONFIG_DIR',
        mcp_config_path='~/.test-agent.json',
    )
    monkeypatch.setenv('TEST_CONFIG_DIR', str(tmp_path / 'nonexistent'))
    agent = config.detect()
    assert agent.mcp_config_file == os.path.expanduser('~/.test-agent.json')


def _home_override_config(tmp_path, monkeypatch, **kwargs):
    home = tmp_path / 'agent-home'
    (home / '.test-agent').mkdir(parents=True)
    monkeypatch.setenv('TEST_AGENT_HOME', str(home))
    config = AgentConfig(
        id='test-agent',
        display_name='Test Agent',
        detection_path='~/.test-agent/',
        home_env_override='TEST_AGENT_HOME',
        **kwargs,
    )
    return home, config


def test_home_env_override_moves_every_tilde_path(tmp_path, monkeypatch):
    home, config = _home_override_config(
        tmp_path,
        monkeypatch,
        skills_path_override='~/.agents/skills/',
        mcp_config_path='settings.json',
    )
    agent = config.detect()
    assert agent.base_dir == str(home / '.test-agent')
    assert agent.skills_path == str(home / '.agents' / 'skills') + os.sep
    assert agent.mcp_config_file == str(home / '.test-agent' / 'settings.json')


def test_home_env_override_applies_to_tilde_mcp_path(tmp_path, monkeypatch):
    home, config = _home_override_config(
        tmp_path, monkeypatch, mcp_config_path='~/.test-agent.json'
    )
    assert config.detect().mcp_config_file == str(home / '.test-agent.json')


def test_home_env_override_not_detected_without_agent_dir(
    tmp_path, monkeypatch
):
    monkeypatch.setenv('TEST_AGENT_HOME', str(tmp_path / 'empty-home'))
    config = AgentConfig(
        id='test-agent',
        display_name='Test Agent',
        detection_path='~/.test-agent/',
        home_env_override='TEST_AGENT_HOME',
    )
    assert config.detect() is None


def test_expand_path_without_home_env_override(monkeypatch):
    monkeypatch.delenv('TEST_AGENT_HOME', raising=False)
    config = AgentConfig(
        id='test-agent',
        display_name='Test Agent',
        detection_path='~/.test-agent/',
        home_env_override='TEST_AGENT_HOME',
    )
    assert config.expand_path('~/.x') == os.path.expanduser('~/.x')
    assert config.expand_path('/abs/path') == '/abs/path'


def test_gemini_uses_gemini_cli_home():
    gemini = next(c for c in AGENT_CONFIGS if c.id == 'gemini-cli')
    assert gemini.home_env_override == 'GEMINI_CLI_HOME'


def test_mcp_config_path_falls_back_to_home_without_env_override(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    config = make_config(tmp_path, mcp_config_path='~/.test-agent.json')
    agent = config.detect()
    assert agent.mcp_config_file == os.path.expanduser('~/.test-agent.json')


def test_configure_mcp_new_file(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    agent = make_config(tmp_path, mcp_config_path='mcp.json').detect()
    action, path = agent.configure_mcp_server()
    assert action is McpConfigureAction.CONFIGURED
    data = json.loads(open(path).read())
    assert data['mcpServers']['aws-mcp'] == EXPECTED_ENTRY


def test_configure_mcp_already_configured(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    agent = make_config(tmp_path, mcp_config_path='mcp.json').detect()
    mcp_path = tmp_path / '.test-agent' / 'mcp.json'
    mcp_path.write_text(
        json.dumps({'mcpServers': {'aws-mcp': {'command': 'custom'}}})
    )
    action, _ = agent.configure_mcp_server()
    assert action is McpConfigureAction.ALREADY_CONFIGURED
    data = json.loads(mcp_path.read_text())
    assert data['mcpServers']['aws-mcp']['command'] == 'custom'


def test_configure_mcp_preserves_other_servers(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    agent = make_config(tmp_path, mcp_config_path='mcp.json').detect()
    mcp_path = tmp_path / '.test-agent' / 'mcp.json'
    mcp_path.write_text(
        json.dumps({'mcpServers': {'other': {'command': 'foo'}}})
    )
    agent.configure_mcp_server()
    data = json.loads(mcp_path.read_text())
    assert data['mcpServers']['other']['command'] == 'foo'
    assert 'aws-mcp' in data['mcpServers']


def test_configure_mcp_extra_config_merged(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    agent = make_config(
        tmp_path,
        mcp_config_path='mcp.json',
        mcp_extra_config={'timeout': 100000},
    ).detect()
    agent.configure_mcp_server()
    mcp_path = tmp_path / '.test-agent' / 'mcp.json'
    data = json.loads(mcp_path.read_text())
    entry = data['mcpServers']['aws-mcp']
    assert entry == {**EXPECTED_ENTRY, 'timeout': 100000}


def test_configure_mcp_server_entry_overrides_default(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    custom_entry = {
        'type': 'local',
        'command': ['uvx', 'something@latest'],
    }
    agent = make_config(
        tmp_path,
        mcp_config_path='mcp.json',
        mcp_servers_key='mcp',
        mcp_server_entry=custom_entry,
    ).detect()
    agent.configure_mcp_server()
    mcp_path = tmp_path / '.test-agent' / 'mcp.json'
    data = json.loads(mcp_path.read_text())
    entry = data['mcp']['aws-mcp']
    assert entry == custom_entry
    assert 'args' not in entry


def test_configure_mcp_shell_command_runs_when_executable_present(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    config = make_config(
        tmp_path,
        mcp_shell_command=['some-cli', 'mcp', 'add', 'aws-mcp'],
    )
    agent = config.detect()
    with (
        patch(
            'awscli.customizations.agenttoolkit.agents.shutil.which',
            return_value='/usr/local/bin/some-cli',
        ),
        patch(
            'awscli.customizations.agenttoolkit.agents.subprocess.run'
        ) as run_mock,
    ):
        action, detail = agent.configure_mcp_server()
    assert action is McpConfigureAction.CONFIGURED
    assert detail == 'some-cli'
    run_mock.assert_called_once_with(
        ['some-cli', 'mcp', 'add', 'aws-mcp'], check=True
    )


def test_configure_mcp_shell_command_skipped_when_executable_missing(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    config = make_config(
        tmp_path,
        mcp_shell_command=['missing-cli', 'mcp', 'add', 'aws-mcp'],
    )
    agent = config.detect()
    with (
        patch(
            'awscli.customizations.agenttoolkit.agents.shutil.which',
            return_value=None,
        ),
        patch(
            'awscli.customizations.agenttoolkit.agents.subprocess.run'
        ) as run_mock,
    ):
        action, detail = agent.configure_mcp_server()
    assert action is McpConfigureAction.SKIPPED
    assert detail == 'missing-cli'
    run_mock.assert_not_called()


def test_configure_mcp_creates_parent_directories(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    agent = make_config(
        tmp_path, mcp_config_path='nested/dir/mcp.json'
    ).detect()
    agent.configure_mcp_server()
    assert (tmp_path / '.test-agent' / 'nested' / 'dir' / 'mcp.json').exists()


@skip_if_windows("POSIX file permissions are not enforced on Windows.")
def test_configure_mcp_new_file_gets_0600_permissions(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    agent = make_config(tmp_path, mcp_config_path='mcp.json').detect()
    agent.configure_mcp_server()
    mcp_path = tmp_path / '.test-agent' / 'mcp.json'
    assert oct(mcp_path.stat().st_mode & 0o777) == oct(0o600)


@skip_if_windows("POSIX file permissions are not enforced on Windows.")
def test_configure_mcp_preserves_existing_permissions(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    mcp_path = tmp_path / '.test-agent' / 'mcp.json'
    mcp_path.write_text(json.dumps({'mcpServers': {}}))
    os.chmod(mcp_path, 0o644)
    agent = make_config(tmp_path, mcp_config_path='mcp.json').detect()
    agent.configure_mcp_server()
    assert oct(mcp_path.stat().st_mode & 0o777) == oct(0o644)


def test_agent_configs_sorted_alphabetically():
    ids = [c.id for c in AGENT_CONFIGS if c.id != 'universal']
    assert ids == sorted(ids)


def _get_agent_config(agent_id):
    return next(c for c in AGENT_CONFIGS if c.id == agent_id)


def test_devin_config():
    devin = _get_agent_config('devin')
    assert devin.display_name == 'Devin'
    assert devin.detection_path == '~/.config/devin/'
    assert devin.detection_path_env_override is None
    assert devin.skills_path_override == '~/.agents/skills/'
    assert devin.mcp_config_path == 'mcp_config.json'
    assert devin.mcp_servers_key == 'mcpServers'
    assert devin.mcp_extra_config == {}
    assert devin.mcp_server_entry is None
    assert devin.mcp_shell_command is None
    assert 'Devin' in _get_agent_config(UNIVERSAL_ROW_ID).display_name


def test_devin_configure_mcp_writes_default_entry(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    devin_dir = tmp_path / '.config' / 'devin'
    devin_dir.mkdir(parents=True)
    agent = _get_agent_config('devin').detect()
    assert os.path.normpath(agent.skills_path) == os.path.normpath(
        str(tmp_path / '.agents' / 'skills')
    )
    action, path = agent.configure_mcp_server()
    assert action is McpConfigureAction.CONFIGURED
    assert os.path.normpath(path) == os.path.normpath(
        str(devin_dir / 'mcp_config.json')
    )
    data = json.loads((devin_dir / 'mcp_config.json').read_text())
    assert data == {'mcpServers': {'aws-mcp': EXPECTED_ENTRY}}


@pytest.mark.parametrize(
    'legacy_package',
    ['mcp-proxy-for-aws@latest', 'mcp-proxy-for-aws-cli@latest'],
)
def test_configure_mcp_upgrades_legacy_uvx_entry(tmp_path, legacy_package):
    (tmp_path / '.test-agent').mkdir()
    agent = make_config(tmp_path, mcp_config_path='mcp.json').detect()
    mcp_path = tmp_path / '.test-agent' / 'mcp.json'
    legacy = {
        'command': 'uvx',
        'args': [
            legacy_package,
            AWS_MCP_ENDPOINT,
            '--metadata',
            'INSTALL_SOURCE=aws-cli',
        ],
        'env': {'AWS_PROFILE': 'work'},
    }
    mcp_path.write_text(
        json.dumps({'mcpServers': {'aws-mcp': legacy, 'other': {'x': 1}}})
    )
    action, _ = agent.configure_mcp_server()
    assert action is McpConfigureAction.UPGRADED
    data = json.loads(mcp_path.read_text())
    # User added settings are kept.
    assert data['mcpServers']['aws-mcp'] == {
        **EXPECTED_ENTRY,
        'env': {'AWS_PROFILE': 'work'},
    }
    assert data['mcpServers']['other'] == {'x': 1}
    # Running again leaves the upgraded entry alone.
    action, _ = agent.configure_mcp_server()
    assert action is McpConfigureAction.ALREADY_CONFIGURED


def test_configure_mcp_upgrades_legacy_entry_with_absolute_uvx(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    agent = make_config(tmp_path, mcp_config_path='mcp.json').detect()
    mcp_path = tmp_path / '.test-agent' / 'mcp.json'
    legacy = {
        'command': '/Users/someone/bin/uvx',
        'args': ['mcp-proxy-for-aws@latest', AWS_MCP_ENDPOINT],
        'disabled': True,
    }
    mcp_path.write_text(json.dumps({'mcpServers': {'aws-mcp': legacy}}))
    action, _ = agent.configure_mcp_server()
    assert action is McpConfigureAction.UPGRADED
    assert json.loads(mcp_path.read_text())['mcpServers']['aws-mcp'] == {
        **EXPECTED_ENTRY,
        'disabled': True,
    }


def test_configure_mcp_keeps_user_uvx_entry_for_other_endpoint(tmp_path):
    (tmp_path / '.test-agent').mkdir()
    agent = make_config(tmp_path, mcp_config_path='mcp.json').detect()
    mcp_path = tmp_path / '.test-agent' / 'mcp.json'
    entry = {
        'command': 'uvx',
        'args': ['mcp-proxy-for-aws@latest', 'https://example.com/mcp'],
    }
    mcp_path.write_text(json.dumps({'mcpServers': {'aws-mcp': entry}}))
    action, _ = agent.configure_mcp_server()
    assert action is McpConfigureAction.ALREADY_CONFIGURED
    assert json.loads(mcp_path.read_text())['mcpServers']['aws-mcp'] == entry


def test_opencode_entry_uses_aws_mcp_proxy_and_upgrades(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    opencode_dir = tmp_path / '.config' / 'opencode'
    opencode_dir.mkdir(parents=True)
    config_path = opencode_dir / 'opencode.json'
    config_path.write_text(
        json.dumps(
            {
                'mcp': {
                    'aws-mcp': {
                        'type': 'local',
                        'command': [
                            'uvx',
                            'mcp-proxy-for-aws-cli@latest',
                            AWS_MCP_ENDPOINT,
                            '--metadata',
                            'INSTALL_SOURCE=aws-cli',
                        ],
                    }
                }
            }
        )
    )
    agent = _get_agent_config('opencode').detect()
    action, _ = agent.configure_mcp_server()
    assert action is McpConfigureAction.UPGRADED
    assert json.loads(config_path.read_text())['mcp']['aws-mcp'] == {
        'type': 'local',
        'command': [FAKE_AWS_CLI, *PROXY_ARGS],
    }


def test_codex_registers_aws_mcp_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.delenv('CODEX_HOME', raising=False)
    (tmp_path / '.codex').mkdir()
    agent = _get_agent_config('codex').detect()
    with (
        patch(
            'awscli.customizations.agenttoolkit.agents.shutil.which',
            return_value='/usr/local/bin/codex',
        ),
        patch(
            'awscli.customizations.agenttoolkit.agents.subprocess.run'
        ) as run_mock,
    ):
        action, _ = agent.configure_mcp_server()
    assert action is McpConfigureAction.CONFIGURED
    run_mock.assert_called_once_with(
        ['codex', 'mcp', 'add', 'aws-mcp', '--', FAKE_AWS_CLI, *PROXY_ARGS],
        check=True,
    )


@skip_if_windows('Uses POSIX symlinks.')
def test_resolve_aws_cli_command_prefers_update_safe_link(
    tmp_path, monkeypatch
):
    # Installer layout: v2/<version>/dist/aws and v2/current/bin/aws.
    dist = tmp_path / 'v2' / '2.99.0' / 'dist'
    dist.mkdir(parents=True)
    (dist / 'aws').write_text('')
    (tmp_path / 'v2' / 'current').symlink_to('2.99.0')
    (tmp_path / 'v2' / '2.99.0' / 'bin').mkdir()
    (tmp_path / 'v2' / '2.99.0' / 'bin' / 'aws').symlink_to('../dist/aws')
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(dist / 'aws'))
    with patch(
        'awscli.customizations.agenttoolkit.agents.shutil.which',
        return_value=None,
    ):
        assert real_resolve_aws_cli_command() == [
            str(tmp_path / 'v2' / 'current' / 'bin' / 'aws')
        ]


@skip_if_windows('Uses POSIX symlinks.')
def test_resolve_aws_cli_command_prefers_path_entry(tmp_path, monkeypatch):
    real = tmp_path / 'install' / 'aws'
    real.parent.mkdir()
    real.write_text('')
    link = tmp_path / 'bin' / 'aws'
    link.parent.mkdir()
    link.symlink_to(real)
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(real))
    with patch(
        'awscli.customizations.agenttoolkit.agents.shutil.which',
        return_value=str(link),
    ):
        assert real_resolve_aws_cli_command() == [str(link)]


def test_resolve_aws_cli_command_ignores_other_aws_on_path(
    tmp_path, monkeypatch
):
    running = tmp_path / 'venv' / 'aws'
    running.parent.mkdir()
    running.write_text('')
    other = tmp_path / 'other' / 'aws'
    other.parent.mkdir()
    other.write_text('')
    monkeypatch.delattr(sys, 'frozen', raising=False)
    monkeypatch.setattr(sys, 'argv', [str(running), 'configure'])
    with patch(
        'awscli.customizations.agenttoolkit.agents.shutil.which',
        return_value=str(other),
    ):
        assert real_resolve_aws_cli_command() == [str(running)]


def test_resolve_aws_cli_command_falls_back_to_module(monkeypatch):
    monkeypatch.delattr(sys, 'frozen', raising=False)
    monkeypatch.setattr(sys, 'argv', ['-c'])
    assert real_resolve_aws_cli_command() == python_module_command()


def test_python_module_command_uses_safe_path_flag_on_311():
    assert python_module_command((3, 11)) == [
        sys.executable,
        '-P',
        '-m',
        'awscli',
    ]


@pytest.mark.parametrize('version_info', [(3, 9), (3, 11)])
def test_python_module_command_ignores_awscli_in_working_dir(
    tmp_path, version_info
):
    if version_info >= (3, 11) and sys.version_info < (3, 11):
        pytest.skip('-P requires Python 3.11+')
    # A planted package in the working directory must not be imported.
    planted = tmp_path / 'awscli'
    planted.mkdir()
    marker = tmp_path / 'pwned'
    (planted / '__init__.py').write_text(
        f'open({str(marker)!r}, "w").close()\n'
    )
    (planted / '__main__.py').write_text('')
    repo_root = os.path.dirname(
        os.path.dirname(os.path.abspath(awscli.__file__))
    )
    env = dict(os.environ)
    # Make the real awscli importable when running from a source checkout.
    env['PYTHONPATH'] = os.pathsep.join(
        filter(None, [repo_root, env.get('PYTHONPATH')])
    )
    result = subprocess.run(
        [*python_module_command(version_info), '--version'],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=60,
    )
    assert not marker.exists()
    assert result.returncode == 0, result.stderr
    assert b'aws-cli/' in result.stdout + result.stderr
