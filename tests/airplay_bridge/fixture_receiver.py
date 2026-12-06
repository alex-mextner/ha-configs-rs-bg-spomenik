#!/usr/bin/env python3
# Copyright (C) 2026 alex-mextner
"""A real IPC peer for relay boundary tests; it does not emulate media decoding."""

import argparse
import json
import os
import socket
import struct
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("-kodi", required=True)
parser.add_argument("--control", required=True)
args, _ = parser.parse_known_args()
control = Path(args.control)
control.unlink(missing_ok=True)
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
    server.bind(str(control))
    control.chmod(0o600)
    server.listen(1)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
        peer.connect(args.kodi)
        peer.send(b"J" + json.dumps({"protocol": 1, "event": "idle"}).encode())
        with server.accept()[0] as client:
            client.sendall((str(os.getpid()) + "\n").encode())
            for line in client.makefile("rb"):
                message = json.loads(line)
                if message.get("event") == "fixture-data":
                    nonce = bytes.fromhex(message["session"])
                    payload = bytes.fromhex(message["hex"])
                    peer.sendall(b"T" + nonce + payload)
                elif message.get("event") == "fixture-feedback":
                    peer.settimeout(0.2)
                    try:
                        feedback = peer.recv(1024)
                    except TimeoutError:
                        feedback = b""
                    finally:
                        peer.settimeout(None)
                    client.sendall(
                        json.dumps({"feedback": feedback.hex()}).encode() + b"\n"
                    )
                elif message.get("event") == "fixture-close-feedback":
                    peer.shutdown(socket.SHUT_RD)
                    client.sendall(b'{"feedback_closed":true}\n')
                elif message.get("event") == "fixture-credentials":
                    client.sendall(struct.pack("!I", os.getpid()))
                else:
                    peer.sendall(b"J" + json.dumps(message).encode())
