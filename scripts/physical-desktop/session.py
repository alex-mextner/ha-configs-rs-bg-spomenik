"""
Mirror the active GNOME desktop into a private noVNC transport surface.

No desktop environment or user applications are launched here. Xvfb is only the
framebuffer for FreeRDP, which views the existing GNOME desktop via Desktop Sharing.
RDP and VNC TCP listeners exist only inside an isolated network namespace.
"""

# Path-run standalone script outside an importable package.
# ruff: noqa: INP001

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import signal
import ssl
import subprocess
from asyncio import StreamReader, StreamWriter
from pathlib import Path

BASE = Path.home() / ".local/share/ha-physical-desktop"
STATE = (
    Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    / "ha-physical-desktop"
)
GUI = Path.home() / ".local/share/chatgpt-native-ha/gui-runtime/root"
CONFIG = Path.home() / ".config/ha-physical-desktop"
DISPLAY = ":110"
STABLE_SESSION_SECONDS = 60


def rdp_arguments(
    credentials: dict[str, str], certificate: str, width: int = 1920, height: int = 1080
) -> list[str]:
    """Build FreeRDP arguments pinned to the bridge certificate."""
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate)).hexdigest()
    return [
        "/v:127.0.0.1:3390",
        "/u:" + credentials["username"],
        "/p:" + credentials["password"],
        "/cert:fingerprint:sha256:" + fingerprint,
        f"/size:{width}x{height}",
        "/f",
        "-decorations",
        "/network:lan",
        "/gfx",
        "/bpp:32",
        "-clipboard",
        "/log-level:WARN",
        "/title:Ubuntu physical desktop",
    ]


def next_retry_delay(current: int, lifetime: float) -> int:
    """Back off failed reconnects, but recover quickly after a stable session."""
    return 5 if lifetime >= STABLE_SESSION_SECONDS else min(current * 2, 30)


async def launch_child(
    name: str,
    *args: str,
    env: dict[str, str] | None = None,
    stdin: int | None = None,
) -> asyncio.subprocess.Process:
    """Inherit capped systemd journal output; never append logs in runtime RAM."""
    print(f"Starting physical desktop child: {name}", flush=True)  # noqa: T201 - journal output
    return await asyncio.create_subprocess_exec(
        *args, env=env, stdin=stdin, stderr=asyncio.subprocess.STDOUT
    )


async def wait_tcp(
    port: int,
    process: asyncio.subprocess.Process,
    timeout: float = 20,  # noqa: ASYNC109 - bounds the whole wait
) -> None:
    """Wait until the local TCP port accepts connections."""
    async with asyncio.timeout(timeout):
        while process.returncode is None:
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                await writer.wait_closed()
            except OSError:
                await asyncio.sleep(0.2)
            else:
                return
    message = f"Desktop transport exited before port {port} was ready"
    raise RuntimeError(message)


async def relay_vnc(reader: StreamReader, writer: StreamWriter) -> None:
    """Relay one private-socket client to the local VNC server."""
    tasks = []
    upstream_writer = None
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(
            "127.0.0.1", 5902
        )

        async def copy(source: StreamReader, destination: StreamWriter) -> None:
            while data := await source.read(65536):
                destination.write(data)
                await destination.drain()

        tasks = [
            asyncio.create_task(copy(reader, upstream_writer)),
            asyncio.create_task(copy(upstream_reader, writer)),
        ]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except OSError:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for target in (writer, upstream_writer):
            if target is not None:
                target.close()
                with contextlib.suppress(OSError):
                    await target.wait_closed()


async def serve() -> None:  # noqa: PLR0915, PLR0912 - existing orchestration
    """Run the isolated RDP-to-VNC transport until stopped."""
    parent_netns = os.environ.get("HA_DESKTOP_PARENT_NETNS")
    if (
        not parent_netns
        or parent_netns == Path("/proc/self/ns/net").readlink().as_posix()  # noqa: ASYNC240 - tiny procfs read
    ):
        message = "Physical desktop transport requires a private network namespace"
        raise RuntimeError(message)
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    STATE.chmod(0o700)
    credentials = json.loads((CONFIG / "credentials.json").read_text())
    auth = STATE / "Xauthority"
    subprocess.run(  # noqa: ASYNC221, S603 - fixed argv, brief setup call
        ["/usr/bin/xauth", "-f", str(auth), "add", DISPLAY, ".", secrets.token_hex(16)],
        check=True,
        capture_output=True,
    )
    transport_env = {
        **os.environ,
        "DISPLAY": DISPLAY,
        "XAUTHORITY": str(auth),
        "XDG_SESSION_TYPE": "x11",
    }
    transport_env.pop("WAYLAND_DISPLAY", None)
    gui_env = {
        **transport_env,
        "LD_LIBRARY_PATH": str(GUI / "usr/lib/x86_64-linux-gnu"),
    }
    children = []
    tasks = []
    server = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async def launch(
        name: str,
        *args: str,
        env: dict[str, str] | None = None,
        stdin: int | None = None,
    ) -> asyncio.subprocess.Process:
        process = await launch_child(name, *args, env=env, stdin=stdin)
        children.append(process)
        return process

    async def reconnect() -> None:
        args = rdp_arguments(credentials, (CONFIG / "tls.crt").read_text())
        retry = 5
        while not stop.is_set():
            started = loop.time()
            process = await launch(
                "rdp",
                str(BASE / "runtime/usr/bin/xfreerdp"),
                "/args-from:stdin",
                env=transport_env,
                stdin=asyncio.subprocess.PIPE,
            )
            process.stdin.write(("\n".join(args) + "\n").encode())
            await process.stdin.drain()
            process.stdin.close()
            code = await process.wait()
            children.remove(process)
            # A disconnected/locked desktop leaves a blank transport, never a
            # second desktop session and never a screenshot of the last frame.
            await asyncio.to_thread(
                subprocess.run,
                ["/usr/bin/xsetroot", "-solid", "black"],
                env=transport_env,
                capture_output=True,
                timeout=3,
                check=False,
            )
            print(  # noqa: T201 - journal output
                f"Physical GNOME disconnected ({code}); retry in {retry}s",
                flush=True,
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), retry)
            retry = next_retry_delay(retry, loop.time() - started)

    try:
        grd = await launch(
            "gnome",
            "/usr/libexec/gnome-remote-desktop-daemon",
            "--rdp-port=3390",
            "--max-parallel-connections=1",
        )
        xvfb = await launch(
            "framebuffer",
            str(GUI / "usr/bin/Xvfb"),
            DISPLAY,
            "-screen",
            "0",
            "1920x1080x24",
            "-nolisten",
            "tcp",
            "-auth",
            str(auth),
            env=gui_env,
        )
        async with asyncio.timeout(10):
            while not Path("/tmp/.X11-unix/X110").exists():  # noqa: ASYNC240, S108 - fixed X socket
                if xvfb.returncode is not None:
                    message = "Transport framebuffer failed to start"
                    raise RuntimeError(message)
                await asyncio.sleep(0.1)
        vnc = await launch(
            "vnc",
            str(GUI / "usr/bin/x11vnc"),
            "-display",
            DISPLAY,
            "-auth",
            str(auth),
            "-localhost",
            "-rfbport",
            "5902",
            "-forever",
            "-shared",
            "-nopw",
            "-quiet",
            env=gui_env,
        )
        await wait_tcp(5902, vnc)
        await wait_tcp(3390, grd)
        socket_path = STATE / "vnc.sock"
        socket_path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(relay_vnc, path=socket_path)
        socket_path.chmod(0o600)
        tasks = [asyncio.create_task(reconnect()), asyncio.create_task(stop.wait())]
        tasks.extend(asyncio.create_task(child.wait()) for child in (grd, xvfb, vnc))
        print(  # noqa: T201 - journal output
            "Physical desktop transport ready; RDP and VNC are network-isolated",
            flush=True,
        )
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if not stop.is_set():
            message = "Physical desktop transport child stopped"
            raise RuntimeError(message)
    finally:
        stop.set()
        if server:
            server.close()
            await server.wait_closed()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for child in children:
            if child.returncode is None:
                child.terminate()
        for child in children:
            try:
                await asyncio.wait_for(child.wait(), 5)
            except TimeoutError:
                child.kill()
                await child.wait()
        (STATE / "vnc.sock").unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(serve())
