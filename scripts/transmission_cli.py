#!/usr/bin/env python3
"""
JSON CLI for Transmission and the Home Assistant media services.

Authentication, catalog commands, and file selection always use the same HA
services as the web dashboard. Use --via-ha for other torrent operations through
that same service layer.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from transmission_lib import (
    HomeAssistantTransmissionClient,
    TransmissionClient,
    TransmissionError,
    error_report,
)

HTTP_STATUS_MIN = 100
HTTP_STATUS_MAX = 599


class CommandLog:
    """Private diagnostics contain operation names and outcomes, never inputs."""

    def __init__(self, command: str) -> None:
        """Open a private operation log without recording command inputs."""
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        fd, filename = tempfile.mkstemp(
            prefix=f"transmission-cli-{stamp}-", suffix=".log", dir="/tmp"
        )
        os.fchmod(fd, 0o600)
        self.path = Path(filename)
        self.stream = os.fdopen(fd, "w", encoding="utf-8")
        self.started = time.monotonic()
        print(f"Log: {self.path}", file=sys.stderr)  # noqa: T201 -- CLI output is the public command interface.
        self.record("start", {"command": command})

    def record(self, stage: str, details: dict) -> None:
        """Append safe operation metadata and flush it immediately."""
        self.stream.write(
            json.dumps(
                {"time": datetime.now(UTC).isoformat(), "stage": stage, **details},
                ensure_ascii=False,
            )
            + "\n"
        )
        self.stream.flush()

    def close(self, code: int) -> None:
        """Record the exit status and close the private log."""
        self.record(
            "complete",
            {
                "exit_code": code,
                "elapsed_seconds": round(time.monotonic() - self.started, 3),
            },
        )
        self.stream.close()
        print(f"Log: {self.path}", file=sys.stderr)  # noqa: T201 -- CLI output is the public command interface.


def argument_parser() -> argparse.ArgumentParser:
    """Build the command parser shared by interactive and scripted callers."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rpc-url", help="Override local Transmission RPC URL")
    parser.add_argument(
        "--ha-url", default=os.environ.get("HA_URL", "http://127.0.0.1:8123")
    )
    parser.add_argument(
        "--via-ha",
        action="store_true",
        help="Use the same Home Assistant actions as the web dashboard",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("health", "list", "errors", "results", "forget-password"):
        sub.add_parser(name)
    for name in ("status", "auth-status"):
        sub.add_parser(name).add_argument(
            "--local",
            action="store_true",
            help="Inspect saved credentials without contacting RuTracker",
        )
    for name in ("login", "save-credentials"):
        login = sub.add_parser(name)
        login.add_argument(
            "--username", default="", help="Empty reuses the saved username"
        )
        passwords = login.add_mutually_exclusive_group()
        passwords.add_argument(
            "--reuse-saved",
            action="store_true",
            help="Use the server's saved password without a prompt",
        )
        passwords.add_argument(
            "--password-stdin",
            action="store_true",
            help="Read one password line from standard input",
        )
    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument(
        "--media-type", choices=("series", "movies", "both"), default="series"
    )
    search.add_argument("--max-results", type=int, default=8)
    search.add_argument(
        "--verify-mode",
        choices=("none", "quick", "transmission"),
        default="none",
        help="Default does not add test downloads",
    )
    search.add_argument("--forums", help="Optional comma-separated forum ids")
    sub.add_parser("select").add_argument(
        "result_id", help="Search result id, for example rt-123"
    )
    for command in ("files", "start", "stop", "verify", "remove"):
        sub.add_parser(command).add_argument("id", type=int)
    select_files = sub.add_parser(
        "select-files",
        help="Select exact zero-based file indices through HA; paused unless --start",
    )
    select_files.add_argument("id", type=int)
    select_files.add_argument("indices", type=int, nargs="+")
    select_files.add_argument("--start", action="store_true")
    add = sub.add_parser(
        "add",
        help="Add selected result, topic, or magnet through HA; paused by default",
    )
    source = add.add_mutually_exclusive_group()
    source.add_argument("--result-id")
    source.add_argument("--topic-id")
    source.add_argument("--magnet")
    add.add_argument("--download-dir")
    add.add_argument("--labels")
    add.add_argument("--start", action="store_true")
    local = sub.add_parser(
        "add-file", help="Add a local .torrent file directly; paused by default"
    )
    local.add_argument("path", type=Path)
    local.add_argument("--download-dir")
    local.add_argument("--start", action="store_true")
    return parser


def _ha_client(url: str) -> HomeAssistantTransmissionClient:
    token = os.environ.get("HA_TOKEN", "")
    if not token:
        from ha_safe_reload import (  # noqa: PLC0415 -- Token-file support is optional with HA_TOKEN.
            read_token,
        )

        token = read_token(Path(__file__).resolve().parents[1])
    return HomeAssistantTransmissionClient(token, url)


def _password(args: argparse.Namespace) -> str:
    if args.reuse_saved:
        return ""
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    if not sys.stdin.isatty():
        message = "Use --reuse-saved or --password-stdin in a noninteractive session"
        raise ValueError(message)
    return getpass.getpass("RuTracker password (empty reuses saved): ")


def _credential_command(args: argparse.Namespace, client: Any) -> dict:
    """Submit prompted credentials without retaining the password in the dispatcher."""
    password = _password(args)
    try:
        return (
            client.login(args.username, password)
            if args.command == "login"
            else client.save_credentials(args.username, password)
        )
    finally:
        password = ""


def _execute_command(args: argparse.Namespace, client: Any) -> Any:  # noqa: PLR0912 -- One branch per public CLI command.
    """Dispatch the parsed public command to its selected client."""
    if args.command == "health":
        result = client.health()
    elif args.command in {"status", "auth-status"}:
        result = client.auth_status(local_only=args.local)
    elif args.command in {"login", "save-credentials"}:
        result = _credential_command(args, client)
    elif args.command == "forget-password":
        result = client.forget_password()
    elif args.command == "search":
        result = client.search(
            args.query,
            media_type=args.media_type,
            max_results=args.max_results,
            verify_mode=args.verify_mode,
            forums=args.forums,
        )
    elif args.command == "results":
        result = client.results()
    elif args.command == "select":
        result = client.select_result(args.result_id)
    elif args.command == "add":
        result = client.add(
            result_id=args.result_id,
            topic_id=args.topic_id,
            magnet=args.magnet,
            download_dir=args.download_dir,
            labels=args.labels,
            paused=not args.start,
        )
    elif args.command == "list":
        result = client.torrents()
    elif args.command == "errors":
        result = error_report(client)
    elif args.command == "files":
        result = client.files(args.id)
    elif args.command == "select-files":
        result = client.select_files(args.id, args.indices, start=args.start)
    elif args.command == "add-file":
        result = client.add_file(
            args.path, download_dir=args.download_dir, paused=not args.start
        )
    else:
        client.control(args.command, args.id)
        result = {"ok": True, "operation": args.command, "id": args.id}
    return result


def _result_code(args: argparse.Namespace, result: Any) -> int:
    """Honor local status inspection while reporting failed actions as errors."""
    failed = isinstance(result, dict) and (
        result.get("ok") is False or result.get("status") == "error"
    )
    return (
        0 if args.command in {"status", "auth-status"} and args.local else int(failed)
    )


def _result_summary(result: Any, code: int) -> dict:
    """Keep only bounded, non-secret result metadata in the operation log."""
    summary = {
        "ok": not bool(code),
        "status": result.get("status") if isinstance(result, dict) else None,
    }
    if isinstance(result, dict):
        if (
            type(result.get("http_status")) is int
            and HTTP_STATUS_MIN <= result["http_status"] <= HTTP_STATUS_MAX
        ):
            summary["http_status"] = result["http_status"]
        if result.get("access_stage") in {"login_page", "login_submit", "session"}:
            summary["access_stage"] = result["access_stage"]
        if result.get("challenge_evidence") in {
            "cf_mitigated_header",
            "cloudflare_interstitial",
        }:
            summary["challenge_evidence"] = result["challenge_evidence"]
        if type(result.get("password_submitted")) is bool:
            summary["password_submitted"] = result["password_submitted"]
    return summary


def main(argv: list[str] | None = None) -> int:
    """Dispatch a requested command and report its sanitized result."""
    parser = argument_parser()
    args = parser.parse_args(argv)
    ha_commands = {
        "status",
        "auth-status",
        "login",
        "save-credentials",
        "forget-password",
        "search",
        "results",
        "select",
        "add",
        "select-files",
    }
    if args.via_ha and args.command in {"health", "errors", "add-file"}:
        parser.error(f"{args.command} uses direct Transmission RPC; omit --via-ha")
    if args.command == "select-files" and args.rpc_url is not None:
        parser.error(
            "select-files uses Home Assistant's configured Transmission daemon; "
            "use --ha-url instead of --rpc-url"
        )
    log = CommandLog(args.command)
    code = 1
    try:
        client = (
            _ha_client(args.ha_url)
            if args.via_ha or args.command in ha_commands
            else TransmissionClient(args.rpc_url)
        )
        result = _execute_command(args, client)
        print(json.dumps(result, ensure_ascii=False, indent=2))  # noqa: T201 -- CLI output is the public command interface.
        code = _result_code(args, result)
        log.record("result", _result_summary(result, code))
    except (TransmissionError, ValueError, OSError, RuntimeError, ImportError) as exc:
        print(  # noqa: T201 -- CLI output is the public command interface.
            json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        log.record("error", {"error_type": type(exc).__name__})
        return code
    else:
        return code
    finally:
        log.close(code)


if __name__ == "__main__":
    sys.exit(main())
