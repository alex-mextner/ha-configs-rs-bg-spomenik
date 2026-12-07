# Standalone container entry point, executed by path.  # noqa: INP001
"""
Regression cases from python-hass-client ab1bd37043a0447b526654112b9d8594b12757de.

Exercise the real 1.3.1 listener with aiohttp ERROR frames. Authentication is
mocked; no Home Assistant, network connection, or Music Assistant data is used.
"""

# Standalone unittest entry point run by the MA container.

import asyncio
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import aiohttp
from hass_client.client import HomeAssistantClient
from hass_client.exceptions import ConnectionFailed, ConnectionFailedDueToLargeMessage


class ErrorFrameTests(unittest.IsolatedAsyncioTestCase):
    """Exercise listener cleanup for each supported websocket error outcome."""

    async def check_error(
        self,
        error: BaseException,
        expected: type[ConnectionFailed],
        max_msg_size: int = 1024,
    ) -> ConnectionFailed:
        """Return the classified error after verifying listener cleanup."""
        websocket = MagicMock()
        websocket.receive_json = AsyncMock(
            side_effect=[
                {"type": "auth_required", "ha_version": "2026.9.3"},
                {"type": "auth_ok", "ha_version": "2026.9.3"},
            ]
        )
        websocket.send_json = AsyncMock()
        websocket.receive = AsyncMock(
            return_value=aiohttp.WSMessage(aiohttp.WSMsgType.ERROR, error, None)
        )
        websocket.closed = False

        async def close() -> None:
            websocket.closed = True

        websocket.close = AsyncMock(side_effect=close)
        session = MagicMock(spec=aiohttp.ClientSession)
        session.ws_connect = AsyncMock(return_value=websocket)
        client = HomeAssistantClient(
            "ws://unit.test/api/websocket",
            "unit-test-placeholder",
            session,
            max_msg_size=max_msg_size,
        )
        with self.assertRaises(expected) as caught:  # noqa: PT027 -- Standalone unittest suite, without pytest.
            await asyncio.wait_for(client.start_listening(), timeout=1)
        self.assertIs(type(caught.exception), expected)  # noqa: PT009 -- Standalone unittest suite, without pytest.
        self.assertIs(caught.exception.error, error)  # noqa: PT009 -- Standalone unittest suite, without pytest.
        websocket.close.assert_awaited_once()
        self.assertFalse(client.connected)  # noqa: PT009 -- Standalone unittest suite, without pytest.
        self.assertFalse(client._listening)  # noqa: PT009, SLF001 -- Standalone unittest suite, without pytest.
        return caught.exception

    async def test_heartbeat_timeout_is_reconnectable(self) -> None:
        """Classify a missing heartbeat as a reconnectable failure."""
        await self.check_error(
            aiohttp.ServerTimeoutError("No PONG received after 27.5 seconds"),
            ConnectionFailed,
        )

    async def test_connection_reset_is_reconnectable(self) -> None:
        """Classify a reset connection as a reconnectable failure."""
        await self.check_error(
            ConnectionResetError("Connection reset by peer"),
            ConnectionFailed,
        )

    async def test_websocket_protocol_error_stays_reconnectable(self) -> None:
        """Keep generic websocket protocol errors reconnectable."""
        await self.check_error(
            aiohttp.WebSocketError(
                aiohttp.WSCloseCode.PROTOCOL_ERROR, "protocol error"
            ),
            ConnectionFailed,
        )

    async def test_message_too_large_keeps_distinct_exception(self) -> None:
        """Preserve the distinct oversized-message classification."""
        error = await self.check_error(
            aiohttp.WebSocketError(aiohttp.WSCloseCode.MESSAGE_TOO_BIG, "too large"),
            ConnectionFailedDueToLargeMessage,
        )
        self.assertEqual(error.max_msg_size, 1024)  # noqa: PT009 -- Standalone unittest suite, without pytest.


if __name__ == "__main__":
    with tempfile.NamedTemporaryFile(
        mode="w", prefix="ma-hass-client-regression-", suffix=".log", delete=False
    ) as log:

        class Tee:
            """Mirror unittest diagnostics into stderr and the private log."""

            def write(self, text: str) -> None:
                """Write the same diagnostic text to both streams."""
                sys.stderr.write(text)
                log.write(text)

            def flush(self) -> None:
                """Flush both diagnostic streams."""
                sys.stderr.flush()
                log.flush()

        output = Tee()
        output.write(f"{datetime.now(UTC).isoformat()} Log {log.name}\n")
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(ErrorFrameTests)
        result = unittest.TextTestRunner(stream=output, verbosity=2).run(suite)
        output.write(
            f"{datetime.now(UTC).isoformat()} EXIT {int(not result.wasSuccessful())}\n"
        )
        output.flush()
        sys.exit(not result.wasSuccessful())
