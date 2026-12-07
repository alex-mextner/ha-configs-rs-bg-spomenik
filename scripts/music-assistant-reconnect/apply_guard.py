# Standalone container entry point, executed by path.  # noqa: INP001
"""
Backport the upstream hass-client ERROR-frame guard to MA 2.10.4.

Source: https://github.com/music-assistant/python-hass-client/commit/
ab1bd37043a0447b526654112b9d8594b12757de
The complete input and output hashes reject an unexpected dependency version.
"""

# Standalone container entry point, loaded by its filename.

import hashlib
import logging
import sys
import tempfile
from pathlib import Path

ORIGINAL_SHA256 = "0b464086da1215a14250e72c144a7a57acceaa38f863337a939d4588cf04fd55"
LOGGER = logging.getLogger(__name__)
EXPECTED_ARGUMENT_COUNT = 2

PATCHED_SHA256 = "dc7af40887c9c48c16a5e425b1a637734718614870a26066d8c0f5248d0df0f5"
ORIGINAL = (
    b"                    if msg.data.code == aiohttp.WSCloseCode.MESSAGE_TOO_BIG:\n"
)
REPLACEMENT = (
    b"                    # heartbeat timeouts and "
    b"dropped connections arrive as ERROR frames\n  "
    b"                  # too, carrying an exceptio"
    b"n that has no close code\n                    "
    b"if (\n                        isinstance(msg.d"
    b"ata, aiohttp.WebSocketError)\n                "
    b"        and msg.data.code == aiohttp.WSCloseC"
    b"ode.MESSAGE_TOO_BIG\n                    ):\n"
)


def apply(path: Path) -> None:
    """Apply only the exact reviewed upstream patch to the expected source hash."""
    source = path.read_bytes()
    current = hashlib.sha256(source).hexdigest()
    if current == PATCHED_SHA256:
        LOGGER.info("Guard already present; verified SHA256 %s", current)
        return
    if current != ORIGINAL_SHA256:
        message = f"Unexpected hass-client source SHA256: {current}"
        raise RuntimeError(message)
    if source.count(ORIGINAL) != 1:
        message = "Expected exactly one upstream guard location"
        raise RuntimeError(message)
    patched = source.replace(ORIGINAL, REPLACEMENT)
    if hashlib.sha256(patched).hexdigest() != PATCHED_SHA256:
        message = "Backport output does not match the reviewed source"
        raise RuntimeError(message)
    path.write_bytes(patched)
    if hashlib.sha256(path.read_bytes()).hexdigest() != PATCHED_SHA256:
        message = "Written backport failed its checksum"
        raise RuntimeError(message)
    LOGGER.info("Applied upstream ab1bd370; SHA256 %s", PATCHED_SHA256)


def main() -> None:
    """Apply the patch and keep a timestamped diagnostic log."""
    with tempfile.NamedTemporaryFile(
        mode="w", prefix="ma-hass-client-guard-", suffix=".log", delete=False
    ) as log:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(message)s",
            handlers=[logging.StreamHandler(sys.stdout), logging.StreamHandler(log)],
        )
        LOGGER.info("Log %s", log.name)
        try:
            if len(sys.argv) != EXPECTED_ARGUMENT_COUNT:
                message = "Usage: apply_guard.py /path/to/hass_client/client.py"
                raise RuntimeError(message)  # noqa: TRY301 -- Common handler reports validation failures.
            apply(Path(sys.argv[1]))
        except Exception:
            LOGGER.exception("EXIT 1")
            raise
        LOGGER.info("EXIT 0")


if __name__ == "__main__":
    main()
