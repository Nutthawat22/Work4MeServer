"""`work4me init`: create the settings files from templates, never replacing existing ones."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from .config import default_config_path

#: The template's API key. The daemon refuses an OpenCode config that still contains it.
API_KEY_PLACEHOLDER = "replace-with-your-api-key"

SETTINGS_TEMPLATE = """\
# Work4Me settings: KEY=VALUE lines. WORK4ME_* environment variables override them.
# Every setting is listed in the README under "Settings".

# fixture, git-fixture or opencode. Use fixture to try the protocol without a model.
WORK4ME_RUNNER=opencode

# The coding model comes from "model" in opencode.json beside this file.
# Set these to override it, in provider/model format.
# WORK4ME_CODING_MODEL=openai/gpt-5
# WORK4ME_ORCHESTRATOR_MODEL=openai/gpt-5

# To keep API keys out of opencode.json, remove "apiKey" there and name an
# OpenCode auth.json here (absolute path).
# WORK4ME_OPENCODE_AUTH={config_dir}/auth.json

# Docker checks, automatic repair and final suites are enabled by default.
# WORK4ME_OPENCODE_TESTS=true
# WORK4ME_NODE_IMAGE=node:22-bookworm-slim
# Optional OpenCode stacks. Keep profile definitions outside project checkouts.
# WORK4ME_PROFILE_DIR=/absolute/path/to/profiles
# Optional node-postgres profile for the order retry benchmark only.
# WORK4ME_ORDER_BENCHMARK=/absolute/path/to/Work4MeServer/benchmarks/order-retry

# The daemon's state and socket. Work4Me's AI-SDLC adapter reads this file to
# find the daemon, so set WORK4ME_SOCKET here rather than in your shell.
# WORK4ME_STATE_DIR={state_dir}
# WORK4ME_SOCKET={state_dir}/work4me.sock
"""

OPENCODE_TEMPLATE = """\
{{
  "model": "openai/gpt-5",
  "provider": {{
    "openai": {{
      "options": {{
        "apiKey": "{placeholder}"
      }}
    }}
  }}
}}
"""


def _write_new(path: Path, text: str) -> bool:
    """Create `path` with mode 0600. False if it already exists."""
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    return True


def init_config(config_path: Path | None = None, environ: Mapping[str, str] | None = None) -> list[tuple[Path, bool]]:
    """Create the settings file and the OpenCode config beside it. Returns (path, created) pairs."""
    environ = os.environ if environ is None else environ
    settings = (config_path or default_config_path(environ)).expanduser()
    directory = settings.parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_dir = Path(environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "work4me"
    files = (
        (settings, SETTINGS_TEMPLATE.format(config_dir=directory, state_dir=state_dir)),
        (directory / "opencode.json", OPENCODE_TEMPLATE.format(placeholder=API_KEY_PLACEHOLDER)),
    )
    return [(path, _write_new(path, text)) for path, text in files]
