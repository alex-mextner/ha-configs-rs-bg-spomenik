#!/usr/bin/env python3
"""
Pinned Torrent Finder CLI diagnostics using Home Assistant's own credential store.

Usage: ha-rutracker status | login | self-test
The upstream application and its dependencies live in a private eMMC virtualenv.
Credentials and tracker cookies remain inside the existing HA container.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import TextIO

# Persistent private CLI state; ownership and modes are checked before reads/writes.
BASE = Path("/var/tmp/ha-rutracker-cli-20261205")  # noqa: S108
WHEEL = BASE / "downloads/torrent_finder_cli-0.12.2-py3-none-any.whl"
WHEEL_SHA256 = "788d58fc47939548d5588e1040fc722299643828e8c5b11bd19ff2668902a858"
VERSION = "0.12.2"
CONTAINER = "homeassistant-homeassistant-1"
LOG = BASE / "last-result.json"
LAST_LOGIN = BASE / "last-login.json"
HISTORY_LIMIT = 8192
TIMESTAMP_LIMIT = 64
HTTP_STATUS_MIN = 100
HTTP_STATUS_MAX = 599
HTTP_OK = 200
LOGIN_REQUEST_COUNT = 2
MAX_EVIDENCE_ITEMS = 2
PRIVATE_FILE_MODE = 0o600
SAFE_KEYS = frozenset(
    {
        "ok",
        "status",
        "message",
        "client",
        "version",
        "http_status",
        "access_stage",
        "challenge_evidence",
        "password_submitted",
        "password_submission_attempted",
        "password_saved",
        "password_saved_at",
        "cookie_saved",
        "cookie_preserved",
        "checked_at",
        "requests",
        "max_requests",
        "source_verified",
        "checks",
        "authenticated_evidence",
        "dependency_versions",
        "cookie_durability",
    }
)

RUNNER = r'''
import ast
import base64
import contextlib
from datetime import datetime, timezone
import hashlib
from html import unescape
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import stat
import sys
import tempfile
import types
from urllib.parse import urlsplit
import zipfile

VERSION = "0.12.2"
WHEEL_SHA256 = "788d58fc47939548d5588e1040fc722299643828e8c5b11bd19ff2668902a858"
MODULE_SHA256 = "8b1db9f899088f17ebb88a1d385df6375a02da256945082b529eb910511f4cc1"
STORE = Path("/config/.storage/rutracker.credentials")
COOKIE = Path("/config/.storage/rutracker.cookies")
COMPONENT = Path("/config/custom_components/rutracker_transmission")
LOGIN_URL = "https://rutracker.org/forum/login.php"
VERIFY_URL = "https://rutracker.org/forum/index.php"
MAX_BODY = 512 * 1024
logging.disable(logging.CRITICAL)
sys.dont_write_bytecode = True
os.umask(0o077)
signal.alarm(50)


def denied(*args, **kwargs):
    raise RuntimeError("Network is disabled outside the explicit login flow")


network_originals = (
    socket.socket.connect,
    socket.create_connection,
    socket.getaddrinfo,
)
socket.socket.connect = socket.create_connection = socket.getaddrinfo = denied


def result(status, message, **values):
    return {
        "ok": status == "authenticated",
        "status": status,
        "message": message,
        "client": "torrent-finder-cli",
        "version": VERSION,
        "http_status": None,
        "access_stage": "local",
        "challenge_evidence": [],
        "password_submitted": False,
        "password_submission_attempted": False,
        "cookie_saved": False,
        "cookie_preserved": True,
        "checked_at": None,
        "requests": 0,
        "max_requests": 2,
        "source_verified": True,
        **values,
    }


def fingerprint(path):
    try:
        item = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(item.st_mode):
        raise ValueError("Expected a regular application-owned file")
    return (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_mode)


def load_credentials():
    item = STORE.stat(follow_symlinks=False)
    if not stat.S_ISREG(item.st_mode) or stat.S_IMODE(item.st_mode) != 0o600:
        raise ValueError("Credential store permissions need application repair")
    name = "_ha_rutracker_cli_credentials"
    spec = importlib.util.spec_from_file_location(name, COMPONENT / "credentials.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module.CredentialStore(STORE).load()


class CookieStoreError(Exception):
    def __init__(self, replaced, preserved):
        self.replaced = replaced
        self.preserved = preserved


def save_session(session, original):
    """Use the application writer and report any partial storage failure honestly."""
    replaced = False
    temporary = None
    directory = None
    try:
        if fingerprint(COOKIE) != original:
            raise ValueError("The existing application session changed concurrently")
        parts = []
        for cookie in session.cookies:
            if (
                cookie.domain.lstrip(".").lower() != "rutracker.org"
                or cookie.is_expired()
            ):
                continue
            if any(char in cookie.name + cookie.value for char in "\r\n;\x00"):
                raise ValueError("Unexpected cookie encoding")
            parts.append(cookie.name + "=" + cookie.value)
        if not any(part.startswith("bb_session=") and len(part) > 11 for part in parts):
            raise ValueError("No confirmed tracker session")
        source = (COMPONENT / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        functions = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_write_cookie_header"
        ]
        if len(functions) != 1:
            raise ValueError("The application cookie writer could not be located")
        scope = {"Path": Path}
        exec(
            compile(
                ast.Module(body=functions, type_ignores=[]),
                "<application-cookie-writer>",
                "exec",
            ),
            scope,
        )
        fd, temporary = tempfile.mkstemp(
            prefix=".rutracker.cookies.cli.", dir=COOKIE.parent
        )
        os.close(fd)
        directory = os.open(COOKIE.parent, os.O_RDONLY | os.O_DIRECTORY)
        os.fsync(directory)
        scope["_write_cookie_header"](temporary, "; ".join(parts))
        os.chmod(temporary, 0o600)
        with open(temporary, "rb") as stream:
            os.fsync(stream.fileno())
        if fingerprint(COOKIE) != original:
            raise ValueError("The existing application session changed concurrently")
        os.replace(temporary, COOKIE)
        replaced = True
        os.fsync(directory)
    except Exception:
        try:
            preserved = not replaced and fingerprint(COOKIE) == original
        except OSError:
            preserved = None
        raise CookieStoreError(replaced, preserved) from None
    finally:
        if directory is not None:
            os.close(directory)
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def page_evidence(response):
    text = response.text[:MAX_BODY].casefold()
    challenge = []
    if response.headers.get("cf-mitigated", "").casefold() == "challenge":
        challenge.append("cf_mitigated_challenge")
    title_check = re.search(
        ("<title[^>]*>\\s*(just a moment|attention required|checking your browser)"),
        text,
    )
    if title_check and any(
        token in text
        for token in ("cf-chl-", "challenge-platform", "challenges.cloudflare.com")
    ):
        challenge.append("challenge_interstitial")
    login_form = bool(
        re.search(r'name\s*=\s*["\']login_username["\']', text)
        and re.search(r'name\s*=\s*["\']login_password["\']', text)
    )
    html = unescape(text)
    logout_link = bool(
        re.search(
            (
                "<(?:a|form)\\b[^>]*(?:href|action)\\s*=\\s*[\"\\']"
                "[^\"\\']*login\\.php\\?[^\"\\']*\\blogout=1"
            ),
            html,
        )
    )
    captcha = login_form and ("cap_sid" in text or "captcha" in text)
    return challenge, login_form, logout_link, captcha


def run_login(
    client, requests, credentials, original_cookie, send_raw=None, persist=save_session
):
    """Run upstream login once, with one optional authenticated-page confirmation."""
    trace = {
        "count": 0,
        "submitted": False,
        "post_attempted": False,
        "last": None,
        "stage": "login",
        "halted": False,
    }
    instances = []
    base_session = requests.Session

    class GuardedSession(base_session):
        def __init__(self):
            super().__init__()
            self.trust_env = False
            self.max_redirects = 0
            self.mount("https://", requests.adapters.HTTPAdapter(max_retries=0))
            instances.append(self)

        def send(self, prepared, **kwargs):
            allowed = (
                trace["count"] == 0
                and prepared.method == "POST"
                and prepared.url == LOGIN_URL
            ) or (
                trace["count"] == 1
                and prepared.method == "GET"
                and prepared.url == VERIFY_URL
                and trace["stage"] == "confirmation"
            )
            if trace["halted"] or trace["count"] >= 2 or not allowed:
                raise requests.RequestException(
                    "Request budget or origin policy stopped the request"
                )
            if prepared.headers.get("User-Agent") != client._UA["User-Agent"]:
                raise requests.RequestException(
                    "The upstream user agent changed unexpectedly"
                )
            trace["count"] += 1
            trace["last"] = None
            if prepared.method == "POST":
                trace["post_attempted"] = True
            kwargs.update(
                allow_redirects=False, timeout=(5, 15), stream=True, proxies={}
            )
            response = (
                send_raw(self, prepared, **kwargs)
                if send_raw
                else super().send(prepared, **kwargs)
            )
            if response.url != prepared.url:
                raise requests.RequestException("Unexpected response origin")
            if not send_raw:
                body = bytearray()
                try:
                    for chunk in response.iter_content(chunk_size=8192):
                        body.extend(chunk)
                        if len(body) > MAX_BODY:
                            raise requests.RequestException(
                                "Response size limit exceeded"
                            )
                finally:
                    response.close()
                response._content = bytes(body)
                response._content_consumed = True
            response.encoding = "cp1251"
            if prepared.method == "POST":
                trace["submitted"] = True
            trace["last"] = response
            challenge, _, _, _ = page_evidence(response)
            if challenge or response.status_code in (401, 403, 429):
                trace["halted"] = True
            return response

    original_requests = client.requests
    client.requests = types.SimpleNamespace(
        Session=GuardedSession,
        utils=requests.utils,
        RequestException=requests.RequestException,
    )
    checked_at = datetime.now(timezone.utc).isoformat()
    try:
        session, upstream_status = client._login(
            credentials.username, credentials.password
        )
        response = trace["last"]
        code = response.status_code if response is not None else None
        challenge, login_form, logout_link, captcha = (
            page_evidence(response)
            if response is not None
            else ([], False, False, False)
        )
        state = dict(
            http_status=code,
            access_stage="login",
            challenge_evidence=challenge,
            password_submitted=trace["submitted"] if response is not None else None,
            password_submission_attempted=trace["post_attempted"],
            checked_at=checked_at,
            requests=trace["count"],
        )
        if challenge:
            return result(
                "requires_user_verification",
                (
                    "The tracker returned an access-verification p"
                    "age; credentials were not verified."
                ),
                **state,
            )
        if code == 429:
            return result(
                "rate_limited",
                "The tracker requested a pause; no retry was made.",
                **state,
            )
        if code in (401, 403):
            return result(
                "access_denied",
                (
                    "The tracker denied access; this does not esta"
                    "blish an incorrect password."
                ),
                **state,
            )
        if captcha or upstream_status == "captcha":
            return result(
                "captcha_required",
                (
                    "The tracker requires an interactive verificat"
                    "ion; no retry was made."
                ),
                **state,
            )
        if upstream_status == "rejected" and code == 200 and login_form:
            return result(
                "login_failed",
                ("The login form remained visible; credentials were not confirmed."),
                **state,
            )
        if (
            session is None
            or upstream_status != "ok"
            or code not in (200, 301, 302, 303)
        ):
            return result(
                "network_error" if code is None else "unverified",
                (
                    "The client could not confirm a login; the exi"
                    "sting session was preserved."
                ),
                **state,
            )
        if not any(
            cookie.name == "bb_session" and cookie.value for cookie in session.cookies
        ):
            return result(
                "unverified", "The client did not receive a usable session.", **state
            )

        trace["stage"] = "confirmation"
        confirmation = session.get(VERIFY_URL, allow_redirects=False, timeout=(5, 15))
        challenge, login_form, logout_link, captcha = page_evidence(confirmation)
        state.update(
            http_status=confirmation.status_code,
            access_stage="confirmation",
            challenge_evidence=challenge,
            requests=trace["count"],
        )
        if challenge:
            return result(
                "requires_user_verification",
                (
                    "The tracker blocked session confirmation; the"
                    " existing session was preserved."
                ),
                **state,
            )
        if confirmation.status_code == 429:
            return result(
                "rate_limited",
                (
                    "The tracker requested a pause during confirma"
                    "tion; no retry was made."
                ),
                **state,
            )
        if confirmation.status_code in (401, 403):
            return result(
                "access_denied",
                (
                    "The tracker denied session confirmation; the "
                    "existing session was preserved."
                ),
                **state,
            )
        if confirmation.status_code != 200 or login_form or not logout_link:
            return result(
                "unverified",
                ("The response did not contain explicit authenticated-page evidence."),
                **state,
            )
        persist(session, original_cookie)
        return result(
            "authenticated",
            ("Login confirmed and the existing Home Assistant session store updated."),
            cookie_saved=True,
            cookie_preserved=False,
            authenticated_evidence=["same_origin_authenticated_page", "logout_control"],
            **state,
        )
    except CookieStoreError as error:
        last = trace["last"]
        return result(
            "store_error",
            (
                "Login was confirmed but the session store cou"
                "ld not be completed reliably."
            ),
            cookie_saved=error.replaced,
            cookie_preserved=error.preserved,
            cookie_durability="unknown" if error.replaced else "previous_store",
            http_status=last.status_code if last is not None else None,
            access_stage="session_store",
            requests=trace["count"],
            password_submitted=trace["submitted"],
            password_submission_attempted=trace["post_attempted"],
            checked_at=checked_at,
        )
    except requests.RequestException:
        last = trace["last"]
        return result(
            "network_error",
            "The bounded request could not complete; no retry was made.",
            http_status=last.status_code if last is not None else None,
            access_stage=trace["stage"],
            requests=trace["count"],
            password_submitted=trace["submitted"] if trace["submitted"] else None,
            password_submission_attempted=trace["post_attempted"],
            checked_at=checked_at,
        )
    finally:
        client.requests = original_requests
        for session in instances:
            session.close()


def self_test(client, requests):
    checks = []
    scenarios = [
        (
            "challenge",
            403,
            {"cf-mitigated": "challenge"},
            "<title>Just a moment...</title>",
            False,
            None,
            "requires_user_verification",
            1,
        ),
        ("plain_forbidden", 403, {}, "Forbidden", False, None, "access_denied", 1),
        ("rate_limit", 429, {}, "Slow down", False, None, "rate_limited", 1),
        (
            "returned_form_unverified",
            200,
            {},
            '<input name="login_username"><input name="login_password">',
            False,
            None,
            "login_failed",
            1,
        ),
        ("ambiguous", 200, {}, "<title>Forum</title>", False, None, "unverified", 1),
        (
            "cookie_only",
            302,
            {},
            "",
            True,
            (200, {}, "<title>Public forum</title>"),
            "unverified",
            2,
        ),
        (
            "confirmation_blocked",
            302,
            {},
            "",
            True,
            (403, {"cf-mitigated": "challenge"}, "blocked"),
            "requires_user_verification",
            2,
        ),
        (
            "confirmation_network_error",
            302,
            {},
            "",
            True,
            "network_error",
            "network_error",
            2,
        ),
        (
            "success",
            302,
            {},
            "",
            True,
            (200, {}, '<a href="login.php?logout=1">Exit</a>'),
            "authenticated",
            2,
        ),
    ]
    fake_credentials = types.SimpleNamespace(
        username="fixture-user", password="fixture-pass"
    )
    for name, code, headers, body, cookie, confirmation, expected, count in scenarios:
        persisted = []
        calls = []

        def fake_send(session, prepared, **kwargs):
            assert kwargs["allow_redirects"] is False and kwargs["proxies"] == {}
            assert kwargs["timeout"] == (5, 15) and kwargs.get("verify", True) is True
            calls.append((prepared.method, prepared.url))
            if len(calls) == 1:
                values = (code, headers, body)
                if cookie:
                    session.cookies.set(
                        "bb_session",
                        "fixture-session",
                        domain=".rutracker.org",
                        path="/",
                    )
            else:
                if confirmation == "network_error":
                    raise requests.ConnectionError("Fixture confirmation failure")
                values = confirmation
            response = requests.Response()
            response.status_code, response.headers = (
                values[0],
                requests.structures.CaseInsensitiveDict(values[1]),
            )
            response._content = values[2].encode("cp1251")
            response._content_consumed = True
            response.url = prepared.url
            return response

        value = run_login(
            client,
            requests,
            fake_credentials,
            None,
            send_raw=fake_send,
            persist=lambda session, original: persisted.append(True),
        )
        assert value["status"] == expected and value["requests"] == count, name
        assert bool(persisted) == (expected == "authenticated"), name
        assert "fixture-" not in json.dumps(value), name
        if name == "confirmation_network_error":
            assert (
                value["http_status"] is None and value["access_stage"] == "confirmation"
            )
        checks.append(name)
    for replaced, preserved in [(False, True), (True, False)]:
        calls = []

        def fail_store(session, original):
            raise CookieStoreError(replaced, preserved)

        value = run_login(
            client,
            requests,
            fake_credentials,
            None,
            send_raw=fake_send,
            persist=fail_store,
        )
        assert (
            value["status"] == "store_error" and value["cookie_preserved"] is preserved
        )
        assert value["cookie_saved"] is replaced and value["http_status"] == 200
        checks.append(
            "store_failure_after_replace"
            if replaced
            else "store_failure_before_replace"
        )
    return result(
        "self_test_passed",
        "Offline response classification checks passed.",
        ok=True,
        checks=checks,
        requests=0,
    )


def execute(payload):
    wheel = base64.b64decode(payload["wheel"], validate=True)
    if hashlib.sha256(wheel).hexdigest() != WHEEL_SHA256:
        return result(
            "integrity_error",
            "The installed wheel failed its release checksum.",
            source_verified=False,
        )
    with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
        if (
            hashlib.sha256(archive.read("torrent_finder/rutracker.py")).hexdigest()
            != MODULE_SHA256
        ):
            return result(
                "integrity_error",
                "The client source differs from the reviewed release.",
                source_verified=False,
            )
    fd = os.memfd_create("reviewed-torrent-finder-cli", os.MFD_CLOEXEC)
    with os.fdopen(os.dup(fd), "wb") as stream:
        stream.write(wheel)
    sys.path.insert(0, "/proc/self/fd/" + str(fd))
    try:
        with tempfile.TemporaryDirectory(
            prefix="ha-rutracker-import-", dir="/dev/shm"
        ) as temporary:
            os.environ["XDG_DATA_HOME"] = temporary
            os.environ["TORRENT_FINDER_LANG"] = "en"
            os.environ["TORRENT_SKIP_WARNING"] = "1"
            from torrent_finder import rutracker as client
            import requests

            if payload["action"] == "self-test":
                return self_test(client, requests)
            credentials = load_credentials()
            original_cookie = fingerprint(COOKIE)
            metadata = dict(
                password_saved=bool(credentials),
                password_saved_at=credentials.saved_at if credentials else None,
                dependency_versions={"requests": requests.__version__},
            )
            if payload["action"] == "status":
                return result(
                    "ready" if credentials else "missing_credentials",
                    "Pinned client is available; no tracker request was made.",
                    ok=bool(credentials),
                    **metadata,
                )
            if not credentials:
                return result(
                    "missing_credentials",
                    "No saved credentials are available.",
                    **metadata,
                )
            socket.socket.connect, socket.create_connection, socket.getaddrinfo = (
                network_originals
            )
            value = run_login(client, requests, credentials, original_cookie)
            value.update(metadata)
            return value
    finally:
        os.close(fd)


try:
    payload = json.load(sys.stdin)
    with (
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        value = execute(payload)
except (FileNotFoundError, PermissionError, ValueError):
    value = result(
        "local_configuration_error",
        ("The client or application-owned store could not be read safely."),
    )
except Exception:
    value = result(
        "runner_error",
        (
            "The diagnostic could not complete; inspect th"
            "e local setup without exposing credentials."
        ),
    )
print(json.dumps(value, ensure_ascii=True))
'''


def audit_event(stream: TextIO, stage: str, **values: object) -> None:
    """Append sanitized operation metadata to the private execution log."""
    record = {
        "time": datetime.now(UTC).isoformat(),
        "stage": stage,
        "client": "torrent-finder-cli",
        "version": VERSION,
        **values,
    }
    stream.write(json.dumps(record, ensure_ascii=True) + "\n")
    stream.flush()


def log_result(value: object) -> None:
    """Atomically publish the latest diagnostic result with private permissions."""
    os.umask(0o077)
    fd, temporary = tempfile.mkstemp(prefix=".last-result.", dir=BASE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(LOG)
    finally:
        Path(temporary).unlink(missing_ok=True)


def normalize_last_login(value: object) -> dict | None:  # noqa: PLR0911, PLR0912 -- Explicit typed allowlist guards.
    """Keep only typed diagnostics from an actual remote login, never free text."""
    if not isinstance(value, dict):
        return None
    if (
        value.get("source", value.get("client")) != "torrent-finder-cli"
        or value.get("version") != VERSION
    ):
        return None
    checked_at = value.get("checked_at")
    try:
        if not isinstance(checked_at, str) or len(checked_at) > TIMESTAMP_LIMIT:
            return None
        checked = datetime.fromisoformat(checked_at)
        if checked.tzinfo is None or checked.utcoffset() is None:
            return None
    except ValueError:
        return None
    status = value.get("status")
    if not isinstance(status, str) or status not in {
        "authenticated",
        "requires_user_verification",
        "rate_limited",
        "access_denied",
        "captcha_required",
        "login_failed",
        "network_error",
        "unverified",
        "store_error",
    }:
        return None
    count, code = value.get("requests"), value.get("http_status")
    if type(count) is not int or count not in (1, 2):
        return None
    if code is not None and (
        type(code) is not int or not HTTP_STATUS_MIN <= code <= HTTP_STATUS_MAX
    ):
        return None
    stage = value.get("access_stage")
    if not isinstance(stage, str) or stage not in {
        "login",
        "confirmation",
        "session_store",
    }:
        return None
    evidence = value.get("challenge_evidence", [])
    authenticated = value.get("authenticated_evidence", [])
    if (
        not isinstance(evidence, list)
        or len(evidence) > MAX_EVIDENCE_ITEMS
        or any(
            item not in ("cf_mitigated_challenge", "challenge_interstitial")
            for item in evidence
        )
    ):
        return None
    if (
        not isinstance(authenticated, list)
        or len(authenticated) > MAX_EVIDENCE_ITEMS
        or any(
            item not in ("same_origin_authenticated_page", "logout_control")
            for item in authenticated
        )
    ):
        return None
    submitted = value.get("password_submitted")
    written = value.get("cookie_written", value.get("cookie_saved"))
    preserved = value.get("cookie_preserved")
    if submitted is not None and type(submitted) is not bool:
        return None
    if type(written) is not bool or (
        preserved is not None and type(preserved) is not bool
    ):
        return None
    if status == "authenticated" and not (
        code == HTTP_OK
        and stage == "confirmation"
        and count == LOGIN_REQUEST_COUNT
        and submitted is True
        and written is True
        and set(authenticated) == {"same_origin_authenticated_page", "logout_control"}
    ):
        return None
    return {
        "schema_version": 1,
        "source": "torrent-finder-cli",
        "version": VERSION,
        "checked_at": checked_at,
        "status": status,
        "http_status": code,
        "access_stage": stage,
        "challenge_evidence": evidence,
        "authenticated_evidence": authenticated,
        "password_submitted": submitted,
        "requests": count,
        "cookie_written": written,
        "cookie_preserved": preserved,
    }


def load_last_login() -> tuple[dict | None, str]:  # noqa: PLR0911 -- Distinct safe read outcomes.
    """Report missing or damaged history without implying authorization."""
    try:
        fd = os.open(
            LAST_LOGIN, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        )
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) != PRIVATE_FILE_MODE
            ):
                return None, "invalid"
            if info.st_uid != os.getuid() or info.st_size > HISTORY_LIMIT:
                return None, "invalid"
            text = stream.read(HISTORY_LIMIT + 1)
            if len(text) > HISTORY_LIMIT:
                return None, "invalid"
        parsed = json.loads(text)
        normalized = normalize_last_login(parsed)
        if normalized is None or normalized != parsed:
            return None, "invalid"
    except FileNotFoundError:
        return None, "missing"
    except (ValueError, UnicodeError):
        return None, "invalid"
    except OSError:
        return None, "unreadable"
    else:
        return normalized, "recorded"


def save_last_login(value: object) -> None:
    """Serialize atomic private writes and preserve newer concurrent outcomes."""
    record = normalize_last_login(value)
    if record is None:
        message = "Not a complete safe remote login outcome"
        raise ValueError(message)
    lock = os.open(
        BASE / "last-login.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        0o600,
    )
    try:
        info = os.fstat(lock)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != PRIVATE_FILE_MODE
        ):
            message = "Unsafe login-history lock"
            raise OSError(message)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous, state = load_last_login()
        if state not in {"missing", "recorded"}:
            message = "Existing login history could not be read safely"
            raise OSError(message)
        if previous and datetime.fromisoformat(
            previous["checked_at"]
        ) >= datetime.fromisoformat(record["checked_at"]):
            return
        fd, temporary = tempfile.mkstemp(prefix=".last-login.", dir=BASE)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(record, stream, ensure_ascii=True, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            Path(temporary).replace(LAST_LOGIN)
            directory = os.open(BASE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(temporary).unlink(missing_ok=True)
    finally:
        os.close(lock)


def attach_login_history(action: str, value: dict) -> dict:
    """Attach persisted diagnostics without changing the live authorization state."""
    value["status_scope"] = {
        "status": "local_readiness",
        "self-test": "local_self_test",
        "login": "login",
    }[action]
    failed = False
    if action == "login" and normalize_last_login(value) is not None:
        try:
            save_last_login(value)
        except (OSError, ValueError):
            failed = True
    value["last_login"], state = load_last_login()
    value["last_login_state"] = "save_failed" if failed else state
    return value


def main() -> int:
    """Run the requested bounded diagnostic and emit its safe JSON result."""
    parser = argparse.ArgumentParser(
        description=(
            "Use pinned Torrent Finder inside the existing"
            " HA application context; emit safe JSON."
        )
    )
    parser.add_argument(
        "action",
        choices=("status", "login", "self-test"),
        help=(
            "status is offline; login makes one bounded lo"
            "gin flow; self-test is offline"
        ),
    )
    args = parser.parse_args()
    started = time.monotonic()
    os.umask(0o077)
    try:
        fd, audit_path = tempfile.mkstemp(
            prefix="ha-rutracker-cli-"
            + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            + "-",
            suffix=".jsonl",
            dir="/tmp",
        )
        audit = os.fdopen(fd, "w", encoding="utf-8")
        audit_event(audit, "start", action=args.action)
    except OSError:
        print(  # noqa: T201 -- CLI output is the public command interface.
            json.dumps(
                {
                    "ok": False,
                    "status": "audit_unavailable",
                    "message": (
                        "A private execution log could not be initiali"
                        "zed; no action was started."
                    ),
                }
            )
        )
        return 2
    print(f"Private execution log: {audit_path}", file=sys.stderr)  # noqa: T201 -- CLI output is the public command interface.
    value = None
    try:
        wheel = WHEEL.read_bytes()
        if hashlib.sha256(wheel).hexdigest() != WHEEL_SHA256:
            message = "Release integrity check failed"
            raise ValueError(message)  # noqa: TRY301 -- Common handler reports validation failures.
        audit_event(audit, "package_verified", action=args.action)
        payload = json.dumps(
            {"action": args.action, "wheel": base64.b64encode(wheel).decode("ascii")}
        )
        audit_event(audit, "application_diagnostic", action=args.action)
        completed = subprocess.run(  # noqa: S603 -- Fixed Docker argv; no shell or executable from input.
            ["docker", "exec", "-i", CONTAINER, "python3", "-B", "-c", RUNNER],  # noqa: S607 -- Docker is resolved from the operator-managed PATH.
            input=payload,
            text=True,
            capture_output=True,
            timeout=55,
            check=False,
        )
        if completed.returncode != 0:
            value = {
                "ok": False,
                "status": "runner_unavailable",
                "message": (
                    "The existing Home Assistant diagnostic proces"
                    "s did not finish normally."
                ),
            }
        else:
            parsed = json.loads(completed.stdout)
            if not isinstance(parsed, dict) or set(parsed) - SAFE_KEYS:
                message = "Unexpected diagnostic output"
                raise ValueError(message)  # noqa: TRY301 -- Common handler reports validation failures.
            value = parsed
    except subprocess.TimeoutExpired:
        value = {
            "ok": False,
            "status": "deadline_exceeded",
            "message": (
                "The diagnostic exceeded its time budget; no automatic retry was made."
            ),
        }
    except (OSError, ValueError):
        value = {
            "ok": False,
            "status": "local_configuration_error",
            "message": "The pinned package or application context is unavailable.",
        }
    value.setdefault("client", "torrent-finder-cli")
    value.setdefault("version", VERSION)
    attach_login_history(args.action, value)
    exit_code = 0 if value.get("ok") else 2
    audit_event(
        audit,
        "finished",
        action=args.action,
        outcome=value.get("status"),
        http_status=value.get("http_status"),
        requests=value.get("requests"),
        exit=exit_code,
        elapsed_seconds=round(time.monotonic() - started, 3),
        result=value,
    )
    audit.close()
    try:
        log_result(value)
    except OSError:
        print("Private latest-result file could not be saved.", file=sys.stderr)  # noqa: T201 -- CLI output is the public command interface.
    print(f"Private execution log: {audit_path}", file=sys.stderr)  # noqa: T201 -- CLI output is the public command interface.
    print(json.dumps(value, ensure_ascii=False))  # noqa: T201 -- CLI output is the public command interface.
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
