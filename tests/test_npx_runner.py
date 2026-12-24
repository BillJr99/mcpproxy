"""Tests for npx_runner's JSON-RPC framing and lifecycle.

The subprocess is a real Python child that speaks the stdio transport, so id
matching and stderr handling are exercised end to end.  The script is written to
a file rather than passed through ``shlex.split`` of an embedded literal.
"""
import asyncio
import sys
import textwrap

import pytest

import npx_runner


def _server(tmp_path, name: str, source: str) -> str:
    script = tmp_path / f"{name}.py"
    script.write_text(textwrap.dedent(source), encoding="utf-8")
    return f"{sys.executable} {script}"


_NOTIFICATION_FIRST = """
    import json, sys
    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()
    init = json.loads(sys.stdin.readline())
    send({"jsonrpc": "2.0", "id": init["id"],
          "result": {"protocolVersion": "2024-11-05", "capabilities": {},
                     "serverInfo": {"name": "x", "version": "1"}}})
    sys.stdin.readline()  # notifications/initialized
    # A notification arrives before the reply to tools/list.
    send({"jsonrpc": "2.0", "method": "notifications/message",
          "params": {"level": "info", "data": "hello"}})
    req = json.loads(sys.stdin.readline())
    send({"jsonrpc": "2.0", "id": req["id"], "result": {"tools": [{"name": "ping"}]}})
    sys.stdin.readline()  # stay alive until close
"""

_STDERR_CHATTER = """
    import json, sys
    init = json.loads(sys.stdin.readline())
    # More than the 64 KiB pipe buffer, before answering initialize: with a piped
    # and undrained stderr the child would block here.
    sys.stderr.write("npm warn" + "x" * 200000)
    sys.stderr.flush()
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": init["id"], "result": {
        "protocolVersion": "2024-11-05", "capabilities": {}}}) + "\\n")
    sys.stdout.flush()
    sys.stdin.readline()
    req = json.loads(sys.stdin.readline())
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"],
                                 "result": {"tools": [{"name": "ping"}]}}) + "\\n")
    sys.stdout.flush()
    sys.stdin.readline()
"""


@pytest.mark.asyncio
async def test_a_notification_is_not_taken_for_the_response(tmp_path):
    session = npx_runner.NpxSession(_server(tmp_path, "notify", _NOTIFICATION_FIRST))
    try:
        await session._start()
        assert await session.list_tools() == [{"name": "ping"}]
    finally:
        await session.close()


_SERVER_REQUEST_FIRST = """
    import json, sys
    init = json.loads(sys.stdin.readline())
    # A request from the server (its own id can repeat an outstanding number).
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": init["id"],
                                 "method": "ping"}) + chr(10))
    sys.stdout.flush()
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": init["id"], "result": {
        "protocolVersion": "2024-11-05", "capabilities": {}}}) + chr(10))
    sys.stdout.flush()
    sys.stdin.readline()  # notifications/initialized, no response expected
    req = json.loads(sys.stdin.readline())
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"],
                                 "result": {"tools": [{"name": "ping"}]}}) + chr(10))
    sys.stdout.flush()
    sys.stdin.readline()
"""


@pytest.mark.asyncio
async def test_a_request_from_the_server_is_not_taken_for_the_response(tmp_path):
    session = npx_runner.NpxSession(_server(tmp_path, "request", _SERVER_REQUEST_FIRST))
    try:
        await asyncio.wait_for(session._start(), timeout=30)
        assert await session.list_tools() == [{"name": "ping"}]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_chatty_stderr_does_not_block_the_handshake(tmp_path):
    """An undrained stderr pipe fills at ~64 KiB and hangs the child."""
    session = npx_runner.NpxSession(_server(tmp_path, "chatter", _STDERR_CHATTER))
    try:
        await asyncio.wait_for(session._start(), timeout=30)
        assert await session.list_tools() == [{"name": "ping"}]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_failed_initialize_clears_the_process(tmp_path):
    """A half-started process must not be reused by the next call."""
    session = npx_runner.NpxSession(f"{sys.executable} -c 'import sys; sys.exit(3)'")
    with pytest.raises(Exception):
        await session._start()
    assert session._proc is None
    assert session._alive() is False


@pytest.mark.asyncio
async def test_get_session_returns_one_session_per_command():
    a = await npx_runner.get_session("echo hi")
    b = await npx_runner.get_session("echo hi")
    c = await npx_runner.get_session("echo bye")
    assert a is b and a is not c
    npx_runner._sessions.clear()
