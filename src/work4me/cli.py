"""Command line: `work4me serve` runs the daemon, `work4me acp` runs the ACP stdio bridge,
`work4me ai-sdlc-acp` runs the ACP agent that AI-SDLC's Code stage drives."""

from __future__ import annotations

import argparse
import logging
import os
import pwd
import sys
from pathlib import Path

from . import __version__
from .config import RUNNERS, load_bridge_settings, load_settings
from .errors import ConfigError


def use_account_home(environ: dict[str, str] | None = None) -> str | None:
    """Point HOME at this account's home directory; return the replaced value, if any.

    AI-SDLC starts the adapter with a sandbox HOME for its agent sessions. The
    daemon's settings file and socket live under the account's real home.
    """
    environ = os.environ if environ is None else environ  # type: ignore[assignment]
    account_home = pwd.getpwuid(os.getuid()).pw_dir
    previous = environ.get("HOME")
    if previous == account_home:
        return None
    environ["HOME"] = account_home
    return previous


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="work4me", description=__doc__)
    parser.add_argument("--version", action="version", version=f"work4me {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the job daemon")
    serve.add_argument("--config", type=Path, help="config file (default: $XDG_CONFIG_HOME/work4me/work4me.env)")
    serve.add_argument("--runner", choices=RUNNERS, help="job executor (overrides WORK4ME_RUNNER)")
    acp = commands.add_parser("acp", help="run the ACP stdio bridge")
    acp.add_argument("--config", type=Path, help="config file (default: $XDG_CONFIG_HOME/work4me/work4me.env)")
    acp.add_argument("--socket", type=Path, help="daemon socket (default: from configuration)")
    init = commands.add_parser("init", help="create the settings files from templates (never replaces them)")
    init.add_argument("--config", type=Path, help="settings file to create (default: $XDG_CONFIG_HOME/work4me/work4me.env)")
    aisdlc = commands.add_parser("ai-sdlc-acp", help="run the ACP agent for AI-SDLC's external Code stage")
    aisdlc.add_argument("--config", type=Path, help="config file (default: $XDG_CONFIG_HOME/work4me/work4me.env)")
    aisdlc.add_argument("--socket", type=Path, help="daemon socket (default: from configuration)")
    profiles = commands.add_parser("profiles", help="validate daemon-managed stack profiles")
    check = profiles.add_subparsers(dest="action", required=True).add_parser("check", help="check a pinned project")
    check.add_argument("name")
    check.add_argument("--repository", type=Path, required=True)
    check.add_argument("--commit", help="full commit SHA (default: HEAD)")
    check.add_argument("--config", type=Path, help="daemon settings file")
    args = parser.parse_args(argv)

    if args.command == "profiles":
        import asyncio
        import json

        from .profile_check import check_profile

        try:
            report = asyncio.run(check_profile(args.name, args.repository, args.commit, args.config))
        except ConfigError as exc:
            print(f"work4me: profile check failed: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(report, indent=2))
        return 0

    if args.command == "init":
        from .init_config import init_config

        try:
            results = init_config(args.config)
        except OSError as exc:
            print(f"work4me: cannot create the settings files: {exc}", file=sys.stderr)
            return 1
        for path, created in results:
            print(f"{'created' if created else 'kept existing'} {path}")
        return 0

    replaced_home = use_account_home() if args.command == "ai-sdlc-acp" else None

    try:
        if args.command == "serve":
            settings = load_settings(config_path=args.config, runner_override=args.runner)
            settings.require_daemon()
            log_level = settings.log_level
        else:
            bridge = load_bridge_settings(config_path=args.config, socket_path=args.socket)
            log_level = bridge.log_level
    except ConfigError as exc:
        print(f"work4me: configuration error: {exc}", file=sys.stderr)
        return 2
    # stdout carries ACP messages in bridge mode, so all logging goes to stderr.
    logging.basicConfig(stream=sys.stderr, level=log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.command == "serve":
        from .server import run_daemon

        return run_daemon(settings)

    if args.command == "ai-sdlc-acp":
        from .aisdlc import run_ai_sdlc_bridge

        log = logging.getLogger("work4me.aisdlc")
        if replaced_home is not None:
            log.info("HOME was %s; using the account's home %s instead", replaced_home, os.environ["HOME"])
        log.info("using the work4me daemon at %s", bridge.socket_path)

        return run_ai_sdlc_bridge(bridge.socket_path)

    from .acp import run_bridge

    return run_bridge(bridge.socket_path)


if __name__ == "__main__":
    raise SystemExit(main())
