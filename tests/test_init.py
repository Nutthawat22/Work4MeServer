"""`work4me init` creates usable settings files from templates and never replaces them."""

from __future__ import annotations

import stat
import subprocess

import pytest
from conftest import WORK4ME

from work4me.config import load_settings, load_bridge_settings
from work4me.errors import ConfigError
from work4me.init_config import API_KEY_PLACEHOLDER, init_config


def test_init_creates_private_templates_and_keeps_existing_files(tmp_path):
    environ = {"XDG_CONFIG_HOME": str(tmp_path / "config"), "XDG_STATE_HOME": str(tmp_path / "state")}
    results = init_config(environ=environ)
    settings, opencode = (path for path, _ in results)
    assert [created for _, created in results] == [True, True]
    assert settings == tmp_path / "config/work4me/work4me.env"
    for path in (settings, opencode):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(settings.parent.stat().st_mode) == 0o700
    assert str(tmp_path / "state/work4me/work4me.sock") in settings.read_text()

    # The template parses; the daemon refuses it until the placeholder key is replaced.
    assert load_bridge_settings(environ).socket_path == tmp_path / "state/work4me/work4me.sock"
    with pytest.raises(ConfigError, match="placeholder API key"):
        load_settings(environ)
    opencode.write_text(opencode.read_text().replace(API_KEY_PLACEHOLDER, "sk-test"))
    loaded = load_settings(environ)
    assert loaded.runner == "opencode" and loaded.coding_model == "openai/gpt-5"

    settings.write_text("WORK4ME_RUNNER=fixture\n")
    assert [created for _, created in init_config(environ=environ)] == [False, False]
    assert settings.read_text() == "WORK4ME_RUNNER=fixture\n"


def test_init_command(tmp_path):
    target = tmp_path / "custom" / "work4me.env"
    out = subprocess.run([*WORK4ME, "init", "--config", str(target)], capture_output=True, text=True, check=True).stdout
    assert out.splitlines() == [f"created {target}", f"created {target.parent / 'opencode.json'}"]
    again = subprocess.run([*WORK4ME, "init", "--config", str(target)], capture_output=True, text=True, check=True)
    assert again.stdout.startswith("kept existing")
