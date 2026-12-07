#!/usr/bin/env python3
"""Home Assistant command-line sensor using the shared Transmission library."""
from __future__ import annotations

import json
from transmission_lib import TransmissionClient, error_report

def main() -> int:
    print(json.dumps(error_report(TransmissionClient()), ensure_ascii=False))
    # HA must receive structured probe errors even when the daemon is unavailable.
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
