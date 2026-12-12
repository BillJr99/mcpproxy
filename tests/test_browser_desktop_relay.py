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


def _start_relay(tmp_path, target_port, listen_port, **extra_env):
    fake = tmp_path / "docker"
    # Record the pump's PID, then run it: docker exec -i CONTAINER PYTHON -c PUMP PORT
    fake.write_text(f'#!/bin/sh\necho $$ >> {tmp_path}/pids\nshift 3\nexec "$@"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ, PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
               RELAY_PYTHON=sys.executable, **extra_env)
    relay = subprocess.Popen(
        [sys.executable, str(RELAY), f"browser:{target_port}:{listen_port}"],
        env=env, stdout=subprocess.PIPE, text=True,
    )
    assert f"relay 127.0.0.1:{listen_port}" in relay.stdout.readline()
    return relay


def _alive(pid):
    try:
        state = Path(f"/proc/{pid}/status").read_text()
    except FileNotFoundError:
        return False
    return True  # a zombie (State: Z) still counts: it has not been reaped


def test_pump_is_reaped_when_the_target_is_down(tmp_path):
    target_port = _free_port()  # nothing listens here
    listen_port = _free_port()
    relay = _start_relay(tmp_path, target_port, listen_port)
    try:
        with socket.create_connection(("127.0.0.1", listen_port), timeout=10) as c:
            assert c.recv(10) == b""  # the relay closes the client side
            deadline = time.time() + 10
            while not (tmp_path / "pids").exists() and time.time() < deadline:
                time.sleep(0.05)
            pid = int((tmp_path / "pids").read_text().split()[0])
            # The client keeps its socket open; the pump must still be reaped.
            deadline = time.time() + 10
            while _alive(pid) and time.time() < deadline:
                time.sleep(0.1)
            assert not _alive(pid)
    finally:
        relay.terminate()
        relay.wait(timeout=10)


def test_large_response_arrives_intact(tmp_path):
    payload = os.urandom(4 * 1024 * 1024)

    class _Blob(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.recv(16)
            self.request.sendall(payload)

    blob = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Blob)
    threading.Thread(target=blob.serve_forever, daemon=True).start()
    listen_port = _free_port()
    relay = _start_relay(tmp_path, blob.server_address[1], listen_port)
    try:
        with socket.create_connection(("127.0.0.1", listen_port), timeout=30) as c:
            c.sendall(b"go")
            got = bytearray()
            while len(got) < len(payload):
                time.sleep(0.001)  # a slow reader, so the pipes fill up
                chunk = c.recv(65536)
                if not chunk:
                    break
                got += chunk
            assert bytes(got) == payload
    finally:
        relay.terminate()
        relay.wait(timeout=10)
        blob.shutdown()
        blob.server_close()


def test_silent_target_is_dropped_after_the_client_finishes(tmp_path):
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen()  # accepts, never replies, never closes
    listen_port = _free_port()
    relay = _start_relay(tmp_path, silent.getsockname()[1], listen_port, RELAY_DRAIN_SECONDS="1")
    try:
        with socket.create_connection(("127.0.0.1", listen_port), timeout=15) as c:
            c.sendall(b"GET / HTTP/1.0\r\n\r\n")
            c.shutdown(socket.SHUT_WR)  # the client is done sending
            assert c.recv(10) == b""  # the relay gives up and closes
    finally:
        relay.terminate()
        relay.wait(timeout=10)
        silent.close()
