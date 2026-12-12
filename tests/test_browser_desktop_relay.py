"""scripts/browser_desktop_relay.py forwards bytes through `docker exec`.

A fake `docker` on PATH runs the relay's byte pump locally, so the test checks
the relay's own plumbing (listen, spawn, copy both ways, close) without Docker.
"""
import os
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

RELAY = Path(__file__).resolve().parent.parent / "scripts" / "browser_desktop_relay.py"


class _Echo(socketserver.BaseRequestHandler):
    def handle(self):
        while data := self.request.recv(65536):
            self.request.sendall(data.upper())


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_relay_copies_bytes_both_ways(tmp_path):
    echo = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=echo.serve_forever, daemon=True).start()
    target_port = echo.server_address[1]
    listen_port = _free_port()

    fake = tmp_path / "docker"
    # docker exec -i CONTAINER PYTHON -c PUMP PORT  ->  PYTHON -c PUMP PORT
    fake.write_text('#!/bin/sh\nshift 3\nexec "$@"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ, PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
               RELAY_PYTHON=sys.executable)
    relay = subprocess.Popen(
        [sys.executable, str(RELAY), f"browser:{target_port}:{listen_port}"],
        env=env, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert f"relay 127.0.0.1:{listen_port}" in relay.stdout.readline()
        for _ in range(2):  # two connections, each through its own pump
            with socket.create_connection(("127.0.0.1", listen_port), timeout=10) as c:
                c.sendall(b"hello desktop")
                got = b""
                deadline = time.time() + 10
                while len(got) < 13 and time.time() < deadline:
                    got += c.recv(65536)
                assert got == b"HELLO DESKTOP"
    finally:
        relay.terminate()
        relay.wait(timeout=10)
        echo.shutdown()
        echo.server_close()
