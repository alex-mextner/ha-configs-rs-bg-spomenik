#!/usr/bin/env python3
"""A Kea control agent stand-in for the home-lan tests.

    fake_kea_agent.py HOST PORT STATEDIR

Answers status-get, lease4-get-all (the leases in STATEDIR/leases.json, default none), lease4-add (appended to
STATEDIR/added.json; result 1 "already exists" for an address already there, like Kea), lease4-update (replaces/creates),
config-set (the whole command saved to STATEDIR/config-set.json), config-get (the last config-set's Dhcp4, else the passive
one), and records every command name in STATEDIR/commands.log. STATEDIR/down makes it answer 500 to everything.
While STATEDIR/auth exists it requires HTTP basic auth like the real agent: user home-lan, the first line of that file as
the password (401 otherwise; a rejected request is logged as '401 <command>').
"""

import base64
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

host, port, state = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3])


def log_command(line: str) -> None:
    with (state / "commands.log").open("a") as log:
        log.write(line + "\n")


def authorized(header: str | None) -> bool:
    """No STATEDIR/auth: everything passes; else the basic auth header of user home-lan and that file's first line."""
    secret = state / "auth"
    if not secret.exists():
        return True
    token = secret.read_text().split("\n")[0]
    return header == "Basic " + base64.b64encode(f"home-lan:{token}".encode()).decode()


def update_leases(command: dict) -> tuple[int, str]:
    """lease4-add (refuses a known address, like Kea) and lease4-update (replaces or creates)."""
    added = state / "added.json"
    items = json.loads(added.read_text()) if added.exists() else []
    address = command["arguments"]["ip-address"]
    known = any(item["ip-address"] == address for item in items)
    if command["command"] == "lease4-add" and known:
        return 1, f"IPv4 lease already exists for {address}"
    added.write_text(
        json.dumps(
            [*[i for i in items if i["ip-address"] != address], command["arguments"]]
        )
    )
    return 0, "ok"


def answer(command: dict) -> tuple[int, str, dict]:
    """(result, text, arguments) for one command."""
    name = command["command"]
    if name == "lease4-get-all":
        leases = state / "leases.json"
        return (
            0,
            "ok",
            {"leases": json.loads(leases.read_text()) if leases.exists() else []},
        )
    if name in {"lease4-add", "lease4-update"}:
        result, text = update_leases(command)
        return result, text, {}
    if name == "config-set":
        (state / "config-set.json").write_text(json.dumps(command))
    if name == "config-get":
        saved = state / "config-set.json"
        passive = {"Dhcp4": {"interfaces-config": {"interfaces": []}}}
        return (
            0,
            "ok",
            json.loads(saved.read_text())["arguments"] if saved.exists() else passive,
        )
    return 0, "ok", {}


class Handler(BaseHTTPRequestHandler):
    def reply(
        self, status: int, body: bytes = b"", headers: tuple[tuple[str, str], ...] = ()
    ) -> None:
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        command = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not authorized(self.headers.get("Authorization")):
            log_command("401 " + command["command"])
            self.reply(
                401,
                headers=(
                    ("WWW-Authenticate", 'Basic realm="home-lan"'),
                    ("Content-Length", "0"),
                ),
            )
            return
        log_command(command["command"])
        if (state / "down").exists():
            self.reply(500)
            return
        result, text, arguments = answer(command)
        body = json.dumps(
            [{"result": result, "text": text, "arguments": arguments}]
        ).encode()
        self.reply(200, body, (("Content-Length", str(len(body))),))

    def log_message(self, *_args):
        pass


HTTPServer((host, port), Handler).serve_forever()
