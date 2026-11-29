#!/usr/bin/env python3
"""
Lab probe: broadcast a DHCPDISCOVER (fixed MAC) every 100 ms and print one line whenever the set of answering servers
changes: '<epoch seconds> <server,server|none>'. The timestamps are the client-visible service timeline.
Reuses the DISCOVER builder and OFFER parser of home-lan (/usr/local/sbin/home-lan), so it tests what the scorer's
probe sees.
"""

import importlib.machinery
import importlib.util
import select
import socket
import struct
import sys
import time

loader = importlib.machinery.SourceFileLoader("home_lan", "/usr/local/sbin/home-lan")
spec = importlib.util.spec_from_loader("home_lan", loader)
hl = importlib.util.module_from_spec(spec)
sys.modules["home_lan"] = hl  # dataclasses looks its module up here
loader.exec_module(hl)

MAC = bytes.fromhex("02005e00ff01")
WINDOW = 0.6  # a server counts as answering for this long after its last OFFER

sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"eth0")
sock.bind(("", 68))
seen: dict[str, float] = {}
last = None
xid = 1
next_send = 0.0
while True:
    now = time.time()
    if now >= next_send:
        sock.sendto(hl.build_discover(xid, MAC), ("255.255.255.255", 67))
        xid += 1
        next_send = now + 0.1
    ready, _, _ = select.select([sock], [], [], 0.02)
    if ready:
        data, (source, _port) = sock.recvfrom(2048)
        if len(data) >= 8:
            offer = hl.parse_offer(data, struct.unpack("!I", data[4:8])[0], source)
            if offer:
                seen[offer.server] = time.time()
    now = time.time()
    state = ",".join(sorted(s for s, t in seen.items() if now - t < WINDOW)) or "none"
    if state != last:
        print(f"{now:.3f} {state}", flush=True)
        last = state
