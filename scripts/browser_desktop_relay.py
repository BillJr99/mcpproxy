#!/usr/bin/env python3
"""Expose a browser container's web desktop on the host's loopback only.

The browser containers share mcpproxy's network namespace and their web
desktops listen on 127.0.0.1 inside it, so nothing else on the Docker network
can reach them and no password is needed.  This relay listens on the host's
127.0.0.1:<port> and, for each connection, runs `docker exec -i <container>`
with a tiny byte pump to the same port inside the namespace.  From another
machine: ssh -N -L <port>:127.0.0.1:<port> <this host>, then open
https://localhost:<port>.

Usage: browser_desktop_relay.py CONTAINER:PORT[:HOST_PORT] [...]

HOST_PORT defaults to PORT.  The container must have /lsiopy/bin/python3 (the
LinuxServer.io images do); set RELAY_PYTHON to use another interpreter path.
"""
import asyncio
import os
import sys

PYTHON = os.environ.get("RELAY_PYTHON", "/lsiopy/bin/python3")

PUMP = r"""
import os, socket, sys, threading
s = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
def up():
    while True:
        b = os.read(0, 65536)
        if not b:
            break
        s.sendall(b)
    try:
        s.shutdown(socket.SHUT_WR)
    except OSError:
        pass
threading.Thread(target=up, daemon=True).start()
while True:
    b = memoryview(s.recv(65536))
    if not b:
        break
    while b:
        b = b[os.write(1, b):]
"""


async def _copy(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


def _handler(container, port):
    async def handle(client_r, client_w):
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", container, PYTHON, "-c", PUMP, str(port),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        upstream = asyncio.create_task(_copy(client_r, proc.stdin))
        try:
            # The connection is over when the container side ends; the client
            # side may end first (a half-close) while the reply is still coming.
            await _copy(proc.stdout, client_w)
        finally:
            upstream.cancel()
            client_w.close()
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
    return handle


async def main(targets):
    servers = []
    for target in targets:
        container, port, *host_port = target.split(":")
        listen = int(host_port[0]) if host_port else int(port)
        servers.append(await asyncio.start_server(_handler(container, int(port)), "127.0.0.1", listen))
        print(f"relay 127.0.0.1:{listen} -> {container}:127.0.0.1:{port}", flush=True)
    await asyncio.gather(*(s.serve_forever() for s in servers))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1:]))
