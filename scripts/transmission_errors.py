#!/usr/bin/env python3
# noqa: EXE001 - Home Assistant launches this non-executable file via python.
"""Home Assistant command-line sensor using the shared Transmission library."""

from __future__ import annotations

import json
import os
from urllib.parse import urlsplit

from transmission_lib import DEFAULT_RPC_URL, TransmissionClient, error_report


def _rpc_url() -> str:
    url = os.environ.get("TRANSMISSION_RPC_URL", DEFAULT_RPC_URL)
    parsed = urlsplit(url)
    hostname = parsed.hostname
    # Reading port also rejects malformed or out-of-range authority ports.
    _ = parsed.port
    if parsed.scheme not in {"http", "https"} or not hostname:
        message = "Transmission RPC URL must have an HTTP(S) authority"
        raise ValueError(message)
    if any(character.isspace() for character in hostname):
        message = "Transmission RPC authority must not contain whitespace"
        raise ValueError(message)
    return url


def main() -> int:
    """Emit the shared sensor record, including invalid configuration as data."""
    try:
        report = error_report(TransmissionClient(_rpc_url()))
    except ValueError as exc:
        report = {
            "ok": False,
            "count": 0,
            "errors": [],
            "torrents": [],
            "probe_error": str(exc),
        }
    print(json.dumps(report, ensure_ascii=False))  # noqa: T201 - HA sensor contract.
    # HA must receive structured probe errors even when the daemon is unavailable.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
