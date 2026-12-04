"""Service configuration from `work4me.env` and the process environment.

The file is `$XDG_CONFIG_HOME/work4me/work4me.env`, defaulting to
`~/.config/work4me/work4me.env`. `WORK4ME_*` variables in the process
environment override values from the file. Other keys in the file are reserved
for the agent runtime and are not interpreted here.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__
from .errors import ConfigError

RUNNERS = ("fixture", "git-fixture", "opencode")
# AF_UNIX sun_path is 108 bytes on Linux, including the terminating NUL.
MAX_SOCKET_PATH_BYTES = 107

_KNOWN_KEYS = frozenset(
    {
        "WORK4ME_STATE_DIR",
        "WORK4ME_SOCKET",
        "WORK4ME_RUNNER",
        "WORK4ME_ORCHESTRATOR_MODEL",
        "WORK4ME_CODING_MODEL",
        "WORK4ME_MAX_SESSIONS",
        "WORK4ME_FIXTURE_STEP_DELAY",
        "WORK4ME_LOG_LEVEL",
        "WORK4ME_OPENCODE_AUTH",
        "WORK4ME_NODE_IMAGE",
    }
)
# Selects the config file itself, so it is read from the environment only.
CONFIG_PATH_KEY = "WORK4ME_CONFIG"
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class Settings:
    config_path: Path
    config_loaded: bool
    state_dir: Path
    socket_path: Path
    runner: str | None
    orchestrator_model: str | None
    coding_model: str | None
    max_sessions: int
    fixture_step_delay: float
    log_level: str
    opencode_auth: Path | None = None
    node_image: str = "node:22-bookworm-slim"

    @property
    def database_path(self) -> Path:
        return self.state_dir / "work4me.db"

    @property
    def lock_path(self) -> Path:
        return self.state_dir / "daemon.lock"

    def require_daemon(self) -> None:
        """Checks that only the daemon needs; the bridge only needs the socket path."""
        if self.runner is None:
            raise ConfigError(
                "WORK4ME_RUNNER is required unless you pass --runner. "
                "Use fixture to run a simulation."
            )
        if self.runner == "opencode":
            for key, value in (
                ("WORK4ME_CODING_MODEL", self.coding_model),
                ("WORK4ME_ORCHESTRATOR_MODEL", self.orchestrator_model),
            ):
                if value is not None and not re.fullmatch(r"[^/\s]+/[^\s]+", value):
                    raise ConfigError(f"{key} must use provider/model format")
            if self.coding_model is None:
                raise ConfigError("WORK4ME_CODING_MODEL is required for the opencode runner")

    def job_settings(self) -> dict[str, Any]:
        """Effective non-secret settings recorded with each job."""
        settings: dict[str, Any] = {
            "work4meVersion": __version__,
            "runner": self.runner,
            "orchestratorModel": self.orchestrator_model,
            "codingModel": self.coding_model,
            "maxSessions": self.max_sessions,
        }
        if self.runner in ("fixture", "git-fixture"):
            settings["fixtureStepDelay"] = self.fixture_step_delay
        if self.runner == "opencode":
            settings["nodeImage"] = self.node_image
        return settings


def default_config_path(environ: Mapping[str, str]) -> Path:
    if environ.get(CONFIG_PATH_KEY):
        return Path(environ[CONFIG_PATH_KEY]).expanduser()
    base = environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "work4me" / "work4me.env"


def parse_env_file(text: str, source: str) -> dict[str, str]:
    """Parse KEY=VALUE lines. Supports comments, `export`, and single or double quotes."""
    values: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not _KEY.fullmatch(key):
            raise ConfigError(f"{source}:{number}: expected KEY=VALUE")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif value[:1] in ("'", '"'):
            raise ConfigError(f"{source}:{number}: unterminated quoted value for {key}")
        values[key] = value
    return values


def _read_values(environ: Mapping[str, str], config_path: Path | None) -> tuple[Path, bool, dict[str, str]]:
    """`WORK4ME_*` values from the config file, overridden by the environment."""
    path = config_path or default_config_path(environ)
    file_values: dict[str, str] = {}
    loaded = False
    if path.exists():
        try:
            file_values = parse_env_file(path.read_text(encoding="utf-8"), str(path))
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read {path}: {exc}") from exc
        loaded = True
    elif config_path is not None or environ.get(CONFIG_PATH_KEY):
        raise ConfigError(f"config file {path} does not exist")
    values = {k: v for k, v in file_values.items() if k.startswith("WORK4ME_")}
    for key, value in environ.items():
        if key.startswith("WORK4ME_") and key != CONFIG_PATH_KEY:
            values[key] = value
    return path, loaded, values


def _text(values: Mapping[str, str], key: str) -> str | None:
    value = values.get(key, "").strip()
    return value or None


def _socket_path(values: Mapping[str, str], environ: Mapping[str, str]) -> tuple[Path, Path]:
    state_dir = Path(_text(values, "WORK4ME_STATE_DIR") or _default_state_dir(environ)).expanduser()
    if not state_dir.is_absolute():
        raise ConfigError("WORK4ME_STATE_DIR must be an absolute path")
    socket_path = Path(_text(values, "WORK4ME_SOCKET") or state_dir / "work4me.sock").expanduser()
    return state_dir, _check_socket_path(socket_path, "WORK4ME_SOCKET")


def _check_socket_path(socket_path: Path, source: str) -> Path:
    if not socket_path.is_absolute():
        raise ConfigError(f"{source} must be an absolute path")
    if len(os.fsencode(socket_path)) > MAX_SOCKET_PATH_BYTES:
        raise ConfigError(
            f"socket path {socket_path} exceeds {MAX_SOCKET_PATH_BYTES} bytes; set {source} to a shorter path"
        )
    return socket_path


def _log_level(values: Mapping[str, str]) -> str:
    log_level = (_text(values, "WORK4ME_LOG_LEVEL") or "INFO").upper()
    if log_level not in _LOG_LEVELS:
        raise ConfigError(f"WORK4ME_LOG_LEVEL must be one of: {', '.join(_LOG_LEVELS)}")
    return log_level


@dataclass(frozen=True)
class BridgeSettings:
    socket_path: Path
    log_level: str


def load_bridge_settings(
    environ: Mapping[str, str] | None = None, config_path: Path | None = None, socket_path: Path | None = None
) -> BridgeSettings:
    """What `work4me acp` needs: the daemon socket and a log level.

    Daemon-only settings are not validated here, so a setting the bridge never
    uses cannot stop it from answering `initialize`.
    """
    environ = os.environ if environ is None else environ
    if socket_path is not None:
        log_level = (environ.get("WORK4ME_LOG_LEVEL") or "INFO").strip().upper()
        return BridgeSettings(
            _check_socket_path(socket_path.expanduser(), "--socket"),
            log_level if log_level in _LOG_LEVELS else "INFO",
        )
    _, _, values = _read_values(environ, config_path)
    _, path = _socket_path(values, environ)
    return BridgeSettings(path, _log_level(values))


def load_settings(
    environ: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    *,
    runner_override: str | None = None,
) -> Settings:
    environ = os.environ if environ is None else environ
    path, loaded, values = _read_values(environ, config_path)
    unknown = sorted(set(values) - _KNOWN_KEYS)
    if unknown:
        raise ConfigError(f"unknown setting(s): {', '.join(unknown)}")

    def text(key: str) -> str | None:
        return _text(values, key)

    state_dir, socket_path = _socket_path(values, environ)

    runner = runner_override if runner_override is not None else text("WORK4ME_RUNNER")
    if runner is not None and runner not in RUNNERS:
        raise ConfigError(f"WORK4ME_RUNNER must be one of: {', '.join(RUNNERS)}")

    log_level = _log_level(values)
    auth = text("WORK4ME_OPENCODE_AUTH")
    auth_path = Path(auth).expanduser() if auth else None
    if runner == "opencode" and auth_path is not None and not auth_path.is_absolute():
        raise ConfigError("WORK4ME_OPENCODE_AUTH must be an absolute path")

    return Settings(
        config_path=path,
        config_loaded=loaded,
        state_dir=state_dir,
        socket_path=socket_path,
        runner=runner,
        orchestrator_model=text("WORK4ME_ORCHESTRATOR_MODEL"),
        coding_model=text("WORK4ME_CODING_MODEL"),
        max_sessions=_int(text("WORK4ME_MAX_SESSIONS"), "WORK4ME_MAX_SESSIONS", default=4, minimum=1, maximum=64),
        fixture_step_delay=_float(text("WORK4ME_FIXTURE_STEP_DELAY"), "WORK4ME_FIXTURE_STEP_DELAY", default=0.05),
        log_level=log_level,
        opencode_auth=auth_path,
        node_image=text("WORK4ME_NODE_IMAGE") or "node:22-bookworm-slim",
    )


def _default_state_dir(environ: Mapping[str, str]) -> Path:
    base = environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "work4me"


def _int(value: str | None, key: str, *, default: int, minimum: int, maximum: int) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except ValueError:
        raise ConfigError(f"{key} must be an integer") from None
    if not minimum <= number <= maximum:
        raise ConfigError(f"{key} must be between {minimum} and {maximum}")
    return number


def _float(value: str | None, key: str, *, default: float) -> float:
    if value is None:
        return default
    try:
        number = float(value)
    except ValueError:
        raise ConfigError(f"{key} must be a number of seconds") from None
    if not math.isfinite(number) or not 0 <= number <= 60:
        raise ConfigError(f"{key} must be between 0 and 60 seconds")
    return number
