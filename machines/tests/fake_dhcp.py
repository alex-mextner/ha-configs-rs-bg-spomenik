#!/usr/bin/env python3
"""A DHCP server stand-in for the home-lan tests: answers every DHCPDISCOVER on 127.0.0.1:PORT with one OFFER per server id.

    fake_dhcp.py PORT FLAGDIR SERVER_ID...

Server SERVER_ID answers only while the file FLAGDIR/SERVER_ID exists, so a test switches servers on and off by
creating and removing files. The reply goes back to the sender's address (real servers broadcast to port 68).
"""

import socket
import struct
import sys
from pathlib import Path

port, flags, ids = int(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:]
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("127.0.0.1", port))
print("ready", flush=True)
while True:
    data, addr = sock.recvfrom(2048)
    if len(data) < 240 or data[0] != 1:
        continue
    for server in ids:
        if not (flags / server).exists():
            continue
        head = struct.pack("!BBBBI", 2, 1, 6, 0, struct.unpack("!I", data[4:8])[0])
        yiaddr = socket.inet_aton("10.77.0.200")
        body = (
            head
            + data[8:16]
            + yiaddr
            + b"\0" * 8
            + data[28:44]
            + b"\0" * 192
            + bytes([99, 130, 83, 99])
        )
        body += bytes([53, 1, 2, 54, 4]) + socket.inet_aton(server) + bytes([255])
        sock.sendto(body, addr)
