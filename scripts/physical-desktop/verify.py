"""Verify the actual framebuffer and keyboard input through HA's admin proxy."""

# Path-run standalone script outside an importable package.
# ruff: noqa: INP001

import argparse
import asyncio
import json
import os
import struct
import tempfile
from pathlib import Path

import aiohttp
from PIL import Image, ImageChops

RFB_FRAMEBUFFER_UPDATE = 0
RFB_BELL = 2
RFB_SERVER_CUT_TEXT = 3


def save_private(image: Image.Image, path: Path) -> None:
    """Atomically save a private screenshot without following destination symlinks."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, name = tempfile.mkstemp(prefix=".frame-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            image.save(handle, format="PNG")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class RFB:
    """Minimal RFB client over HA's WebSocket proxy."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Wrap the WebSocket carrying the RFB stream."""
        self.ws = ws
        self.buffer = bytearray()
        self.width = self.height = 0

    async def read(self, size: int) -> bytes:
        """Read exactly size bytes from the stream."""
        while len(self.buffer) < size:
            message = await self.ws.receive(timeout=20)
            if message.type != aiohttp.WSMsgType.BINARY:
                error = f"Unexpected RFB WebSocket message: {message.type}"
                raise RuntimeError(error)
            self.buffer.extend(message.data)
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data

    async def start(self) -> str:
        """Handshake and return the desktop name."""
        assert (await self.read(12)).startswith(b"RFB ")  # noqa: S101 - protocol check
        await self.ws.send_bytes(b"RFB 003.008\n")
        count = (await self.read(1))[0]
        modes = await self.read(count)
        assert 1 in modes, "Expected private transport without a second login"  # noqa: S101 - protocol check
        await self.ws.send_bytes(b"\x01")
        assert await self.read(4) == b"\0\0\0\0"  # noqa: S101 - protocol check
        await self.ws.send_bytes(b"\x01")
        header = await self.read(24)
        self.width, self.height = struct.unpack(">HH", header[:4])
        name = await self.read(struct.unpack(">I", header[20:])[0])
        fmt = struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
        await self.ws.send_bytes(b"\0\0\0\0" + fmt)
        await self.ws.send_bytes(struct.pack(">BBHi", 2, 0, 1, 0))
        return name.decode(errors="replace")

    async def frame(self) -> Image.Image:
        """Request and return a full framebuffer image."""
        await self.ws.send_bytes(
            struct.pack(">BBHHHH", 3, 0, 0, 0, self.width, self.height)
        )
        image = Image.new("RGB", (self.width, self.height))
        while True:
            kind = (await self.read(1))[0]
            if kind == RFB_FRAMEBUFFER_UPDATE:
                count = struct.unpack(">BH", await self.read(3))[1]
                for _ in range(count):
                    x, y, w, h, encoding = struct.unpack(">HHHHi", await self.read(12))
                    if encoding != 0:
                        error = f"Unexpected RFB encoding {encoding}"
                        raise RuntimeError(error)
                    pixels = await self.read(w * h * 4)
                    tile = Image.frombytes("RGB", (w, h), pixels, "raw", "BGRX")
                    image.paste(tile, (x, y))
                if count:
                    return image
            elif kind == RFB_BELL:
                continue
            elif kind == RFB_SERVER_CUT_TEXT:
                size = struct.unpack(">3xI", await self.read(7))[0]
                await self.read(size)
            else:
                error = f"Unexpected RFB type {kind}"
                raise RuntimeError(error)

    async def key(self, keysym: int) -> None:
        """Press and release a key."""
        for down in (1, 0):
            await self.ws.send_bytes(struct.pack(">BBHI", 4, down, 0, keysym))
            await asyncio.sleep(0.08)


def overview_path(image: Path) -> Path:
    """Name the overview capture beside the first one without overwriting it."""
    return image.with_name(f"{image.stem}-overview.png")


async def run(args: argparse.Namespace) -> None:
    """Capture the framebuffer and optionally verify keyboard input."""
    values = {}
    for line in args.env.read_text().splitlines():
        key, sep, value = line.removeprefix("export ").partition("=")
        if sep:
            values[key.strip()] = value.strip().strip("\"'")
    token = values["HA_TOKEN"]
    url = args.url.rstrip("/")
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True)
    ) as client:
        async with client.ws_connect(url + "/api/websocket") as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": token})
            assert (await ws.receive_json())["type"] == "auth_ok"  # noqa: S101 - protocol check
            await ws.send_json({"id": 1, "type": "ha-ingress/session"})
            session = (await ws.receive_json())["result"]
        async with client.post(
            url + "/api/chatgpt_native/session",
            json=session,
            headers={"Authorization": "Bearer " + token},
        ) as response:
            response.raise_for_status()
        async with client.ws_connect(
            url + "/api/chatgpt_native/websockify",
            protocols=["binary"],
            max_msg_size=16 * 1024 * 1024,
        ) as ws:
            rfb = RFB(ws)
            name = await rfb.start()
            before = await rfb.frame()
            image = args.output.with_suffix(".png")
            save_private(before, image)
            result = {
                "desktop": name,
                "width": rfb.width,
                "height": rfb.height,
                "image": str(image),
            }
            if args.input_test:
                try:
                    await rfb.key(
                        0xFFEB
                    )  # Super: open GNOME overview, no typing into any application.
                    await asyncio.sleep(1)
                    after = await rfb.frame()
                    save_private(after, overview_path(image))
                    result["input_changed_screen"] = (
                        ImageChops.difference(before, after).getbbox() is not None
                    )
                    if not result["input_changed_screen"]:
                        error = "Super key did not change the physical desktop"
                        raise RuntimeError(error)
                finally:
                    # Escape closes the overview; never send it to an unchanged desktop.
                    if result.get("input_changed_screen", True):
                        await rfb.key(0xFF1B)
            print(json.dumps(result, indent=2))  # noqa: T201 - CLI result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--env", type=Path, default=Path.home() / ".env")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path.home() / ".cache/ha-physical-desktop/verification/frame",
    )
    parser.add_argument("--input-test", action="store_true")
    asyncio.run(run(parser.parse_args()))
