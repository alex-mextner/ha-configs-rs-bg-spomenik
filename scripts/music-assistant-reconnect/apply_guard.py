"""Backport the upstream hass-client ERROR-frame guard to MA 2.10.4.

Source: https://github.com/music-assistant/python-hass-client/commit/
ab1bd37043a0447b526654112b9d8594b12757de
The complete input and output hashes reject an unexpected dependency version.
"""

import hashlib
import logging
from pathlib import Path
import sys
import tempfile

ORIGINAL_SHA256 = "0b464086da1215a14250e72c144a7a57acceaa38f863337a939d4588cf04fd55"
PATCHED_SHA256 = "dc7af40887c9c48c16a5e425b1a637734718614870a26066d8c0f5248d0df0f5"
ORIGINAL = b"                    if msg.data.code == aiohttp.WSCloseCode.MESSAGE_TOO_BIG:\n"
REPLACEMENT = b"""                    # heartbeat timeouts and dropped connections arrive as ERROR frames
                    # too, carrying an exception that has no close code
                    if (
                        isinstance(msg.data, aiohttp.WebSocketError)
                        and msg.data.code == aiohttp.WSCloseCode.MESSAGE_TOO_BIG
                    ):
"""


def apply(path: Path) -> None:
    source = path.read_bytes()
    current = hashlib.sha256(source).hexdigest()
    if current == PATCHED_SHA256:
        logging.info("Guard already present; verified SHA256 %s", current)
        return
    if current != ORIGINAL_SHA256:
        raise RuntimeError(f"Unexpected hass-client source SHA256: {current}")
    if source.count(ORIGINAL) != 1:
        raise RuntimeError("Expected exactly one upstream guard location")
    patched = source.replace(ORIGINAL, REPLACEMENT)
    if hashlib.sha256(patched).hexdigest() != PATCHED_SHA256:
        raise RuntimeError("Backport output does not match the reviewed source")
    path.write_bytes(patched)
    if hashlib.sha256(path.read_bytes()).hexdigest() != PATCHED_SHA256:
        raise RuntimeError("Written backport failed its checksum")
    logging.info("Applied upstream ab1bd370; SHA256 %s", PATCHED_SHA256)


def main() -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", prefix="ma-hass-client-guard-", suffix=".log", delete=False
    ) as log:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(message)s",
            handlers=[logging.StreamHandler(sys.stdout), logging.StreamHandler(log)],
        )
        logging.info("Log %s", log.name)
        try:
            if len(sys.argv) != 2:
                raise RuntimeError("Usage: apply_guard.py /path/to/hass_client/client.py")
            apply(Path(sys.argv[1]))
        except Exception:
            logging.exception("EXIT 1")
            raise
        logging.info("EXIT 0")


if __name__ == "__main__":
    main()
