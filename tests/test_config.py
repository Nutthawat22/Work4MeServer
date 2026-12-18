from __future__ import annotations

from pathlib import Path

import pytest

from work4me.config import load_settings, parse_env_file
from work4me.errors import ConfigError


def env_for(tmp_path: Path, **values: str) -> dict[str, str]:
    return {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "config"), **values}


def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config" / "work4me" / "work4me.env"
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return path


def test_defaults_follow_xdg(tmp_path):
    settings = load_settings(env_for(tmp_path, XDG_STATE_HOME=str(tmp_path / "state")))
    assert settings.config_path == tmp_path / "config" / "work4me" / "work4me.env"
    assert not settings.config_loaded
    assert settings.state_dir == tmp_path / "state" / "work4me"
    assert settings.socket_path == tmp_path / "state" / "work4me" / "work4me.sock"
    assert settings.runner is None and settings.max_sessions == 4
    with pytest.raises(ConfigError, match="WORK4ME_RUNNER is required"):
        settings.require_daemon()


def test_file_values_and_environment_overrides(tmp_path):
    write_config(
        tmp_path,
        "# Work4Me\n"
        "export WORK4ME_RUNNER=fixture\n"
        'WORK4ME_ORCHESTRATOR_MODEL="orchestrator-model"\n'
        "WORK4ME_CODING_MODEL='coding-model'\n"
        "WORK4ME_MAX_SESSIONS=3\n"
        "PROVIDER_API_KEY=secret-value\n",
    )
    settings = load_settings(env_for(tmp_path, WORK4ME_MAX_SESSIONS="6", WORK4ME_STATE_DIR=str(tmp_path / "s")))
    assert settings.config_loaded and settings.runner == "fixture"
    assert settings.orchestrator_model == "orchestrator-model" and settings.coding_model == "coding-model"
    assert settings.max_sessions == 6 and settings.state_dir == tmp_path / "s"
    recorded = settings.job_settings()
    assert recorded["orchestratorModel"] == "orchestrator-model" and recorded["maxSessions"] == 6
    assert "secret-value" not in repr(recorded)


@pytest.mark.parametrize(
    "values,message",
    [
        ({"WORK4ME_RUNNER": "unknown"}, "WORK4ME_RUNNER must be one of"),
        ({"WORK4ME_MAX_SESSIONS": "0"}, "between 1 and 64"),
        ({"WORK4ME_MAX_SESSIONS": "two"}, "must be an integer"),
        ({"WORK4ME_FIXTURE_STEP_DELAY": "nan"}, "between 0 and 60"),
        ({"WORK4ME_STATE_DIR": "relative"}, "must be an absolute path"),
        ({"WORK4ME_SOCKET": "/" + "s" * 120}, "exceeds 107 bytes"),
        ({"WORK4ME_TYPO": "1"}, "unknown setting"),
        ({"WORK4ME_LOG_LEVEL": "LOUD"}, "WORK4ME_LOG_LEVEL"),
    ],
)
def test_invalid_settings(tmp_path, values, message):
    with pytest.raises(ConfigError, match=message):
        load_settings(env_for(tmp_path, **values))


def test_runner_flag_overrides_environment(tmp_path):
    settings = load_settings(env_for(tmp_path, WORK4ME_RUNNER="opencode"), runner_override="fixture")
    assert settings.runner == "fixture"


def test_explicit_config_must_exist(tmp_path):
    with pytest.raises(ConfigError, match="does not exist"):
        load_settings(env_for(tmp_path), tmp_path / "missing.env")
    with pytest.raises(ConfigError, match="does not exist"):
        load_settings(env_for(tmp_path, WORK4ME_CONFIG=str(tmp_path / "missing.env")))


def test_opencode_config_follows_selected_settings_file(tmp_path):
    settings_path = tmp_path / "standalone.env"
    settings_path.write_text("WORK4ME_RUNNER=opencode\n")
    (tmp_path / "opencode.json").write_text('{"model":"local/coding"}')
    (tmp_path / "other.json").write_text(
        '{"model":"local/other","provider":{"local":{"options":{"apiKey":"test-key"}}}}'
    )
    settings = load_settings(env_for(tmp_path), settings_path)
    settings.require_daemon()
    assert settings.job_settings()["codingModel"] == "local/coding"

    env = env_for(tmp_path, WORK4ME_OPENCODE_CONFIG="other.json")
    settings = load_settings(env, settings_path)
    assert settings.coding_model == "local/other"
    assert "test-key" not in repr(settings)
    assert "test-key" not in repr(settings.job_settings())

    settings = load_settings({**env, "WORK4ME_CODING_MODEL": "local/override"}, settings_path)
    assert settings.job_settings()["codingModel"] == "local/override"


@pytest.mark.parametrize(
    "content, message",
    [
        (None, "does not exist"),
        ('{"model":', "invalid JSON"),
        ("[]", "must be a JSON object"),
        ('{"model":4}', "model must use provider/model format"),
        ('{"permission":"allow"}', "unsupported OpenCode config field"),
    ],
)
def test_invalid_opencode_config(tmp_path, content, message):
    path = tmp_path / "opencode.json"
    if content is not None:
        path.write_text(content)
    env = env_for(tmp_path, WORK4ME_RUNNER="opencode", WORK4ME_OPENCODE_CONFIG=str(path))
    with pytest.raises(ConfigError, match=message):
        load_settings(env)
    assert load_settings(env, runner_override="fixture").runner == "fixture"


@pytest.mark.parametrize("line", ["JUST_A_KEY", "1BAD=x", "KEY='unterminated"])
def test_env_file_syntax_errors(line):
    with pytest.raises(ConfigError, match="work4me.env:2"):
        parse_env_file(f"# ok\n{line}\n", "work4me.env")


def test_opencode_tests_default_and_override(tmp_path):
    env = env_for(tmp_path, WORK4ME_RUNNER="opencode")
    assert load_settings(env).job_settings()["opencodeTests"] is True
    write_config(tmp_path, "WORK4ME_OPENCODE_TESTS=false\n")
    assert load_settings(env).opencode_tests is False
    assert load_settings({**env, "WORK4ME_OPENCODE_TESTS": "true"}).opencode_tests is True
    with pytest.raises(ConfigError, match="WORK4ME_OPENCODE_TESTS"):
        load_settings({**env, "WORK4ME_OPENCODE_TESTS": "maybe"})


def test_order_benchmark_requires_a_trusted_absolute_fixture(tmp_path):
    env = env_for(tmp_path, WORK4ME_RUNNER="opencode")
    assert load_settings(env).job_settings()["orderBenchmark"] is False
    for invalid in ("app", str(tmp_path)):
        with pytest.raises(ConfigError, match="WORK4ME_ORDER_BENCHMARK"):
            load_settings({**env, "WORK4ME_ORDER_BENCHMARK": invalid})
    trusted = Path(__file__).resolve().parents[1] / "benchmarks" / "order-retry"
    settings = load_settings({**env, "WORK4ME_ORDER_BENCHMARK": str(trusted)})
    assert settings.order_benchmark == trusted
    assert settings.job_settings()["orderBenchmark"] is True
    assert str(trusted) not in str(settings.job_settings())
