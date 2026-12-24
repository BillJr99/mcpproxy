"""
npx_runner.py — Spawn and talk to npx-based MCP servers over stdio.

Each provider YAML that has an ``npx:`` block (instead of a ``code:`` block)
is handled here.  The npx process speaks the MCP stdio transport:
one JSON-RPC object per line on stdout, stdin for requests.

Two use-cases
─────────────
1. Introspection (frontend wizard): spawn → initialize → tools/list → kill.
2. Tool calls (server): one persistent session per npx command string;
   process is (re-)started on demand and reused across calls.
"""

import asyncio
import json
import os
import shlex
import traceback
from typing import Any

# A line this long is not a JSON-RPC message; readline() would raise ValueError
# on it (asyncio's own limit is 64 KiB) and the session reader would die.
_LINE_LIMIT = int(os.environ.get("MCPPROXY_STREAM_LIMIT", str(16 * 1024 * 1024)))


class NpxSession:
    """A long-lived connection to a single npx MCP process."""

    def __init__(self, command: str) -> None:
        self.command = command
        self._parts: list[str] = shlex.split(command)
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_id = 0

    # ── internal ──────────────────────────────────────────────────────────────

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _send(self, msg: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        data = json.dumps(msg, separators=(",", ":")) + "\n"
        self._proc.stdin.write(data.encode())
        await self._proc.stdin.drain()

    async def _recv(self, request_id: int, timeout: float = 30.0) -> dict[str, Any]:
        """Wait for the reply carrying ``request_id``.

        A line read positionally is not necessarily the answer: servers emit
        notifications and server-to-client requests (a ping, ``roots/list``)
        whenever they like, and those carry their own ids, which can repeat a
        number already outstanding.  A message counts as the reply only when it
        has no ``method``; anything else is dropped, which is also what keeps a
        timed-out reply from answering the next call.
        """
        assert self._proc and self._proc.stdout
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError(
                    f"timed out after {timeout}s waiting for JSON-RPC id {request_id}"
                )
            try:
                line = await asyncio.wait_for(
                    self._proc.stdout.readline(), timeout=remaining
                )
            except ValueError:
                raise RuntimeError(
                    "MCP server sent a message longer than "
                    f"{_LINE_LIMIT} bytes. Raise MCPPROXY_STREAM_LIMIT."
                ) from None
            if not line:
                raise EOFError("npx process closed stdout")
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if "method" in msg:
                # A request from the server (ping, roots/list): its own id may
                # repeat a number already outstanding.
                continue
            if msg.get("id") == request_id:
                return msg

    async def _start(self) -> None:
        proc = await asyncio.create_subprocess_exec(
            *self._parts,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            # npx/npm write progress and warnings here; an undrained pipe fills
            # at ~64 KiB and blocks the child before it answers the handshake.
            stderr=asyncio.subprocess.DEVNULL,
            limit=_LINE_LIMIT,
        )
        # Keep any previous process's transports closed rather than leaking them.
        if self._proc is not None:
            await self._terminate(self._proc)
        self._proc = proc
        try:
            # initialize handshake
            rid = self._new_id()
            await self._send({
                "jsonrpc": "2.0", "id": rid, "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "mcpproxy", "version": "1.0"},
                },
            })
            await self._recv(rid, timeout=60)   # initialize response
            # notifications/initialized (no response expected)
            await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            # A half-initialized process must not be reused: _alive() only reads
            # returncode, so the next call would send into a server that never
            # answered initialize and time out instead of restarting.
            await self._terminate(proc)
            if self._proc is proc:
                self._proc = None
            raise

    @staticmethod
    async def _terminate(proc: asyncio.subprocess.Process) -> None:
        """Close a subprocess and its transports, best effort."""
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                pass

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    # ── public ────────────────────────────────────────────────────────────────

    async def list_tools(self) -> list[dict[str, Any]]:
        async with self._lock:
            if not self._alive():
                await self._start()
            rid = self._new_id()
            await self._send({"jsonrpc": "2.0", "id": rid, "method": "tools/list", "params": {}})
            resp = await self._recv(rid)
        if "error" in resp:
            err = resp["error"]
            raise RuntimeError(err.get("message", str(err)))
        return resp.get("result", {}).get("tools", [])

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        async with self._lock:
            if not self._alive():
                await self._start()
            rid = self._new_id()
            await self._send({
                "jsonrpc": "2.0", "id": rid, "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            })
            resp = await self._recv(rid, timeout=120)

        if "error" in resp:
            err = resp["error"]
            return {"ok": False, "error": err.get("message", str(err))}

        result = resp.get("result", {})
        content: list[dict] = result.get("content", [])
        if not content:
            return {"ok": True, **result}

        parts: list[Any] = []
        for item in content:
            if item.get("type") == "text":
                text = item["text"]
                try:
                    parts.append(json.loads(text))
                except json.JSONDecodeError:
                    parts.append(text)
            else:
                parts.append(item)

        return {"ok": True, "result": parts[0] if len(parts) == 1 else parts}

    async def close(self) -> None:
        # Under the lock: killing the process out from under a call in flight
        # leaves it writing to a dead transport and the session half-dead.
        async with self._lock:
            proc, self._proc = self._proc, None
            if proc is not None:
                await self._terminate(proc)


# ---------------------------------------------------------------------------
# Module-level session registry  (one session per command string)
# ---------------------------------------------------------------------------

_sessions: dict[str, NpxSession] = {}
_sessions_lock = asyncio.Lock()


async def get_session(command: str) -> NpxSession:
    """Return the persistent session for *command*, creating it if needed.

    The check-and-create is one atomic step: two coroutines that both saw an
    empty entry used to build two sessions, and only one entered the registry,
    so the other caller's process was never closed.
    """
    async with _sessions_lock:
        session = _sessions.get(command)
        if session is None:
            session = NpxSession(command)
            _sessions[command] = session
        return session


async def introspect(command: str) -> list[dict[str, Any]]:
    """
    Spawn a *fresh* npx process, fetch its tools/list, then shut it down.
    Used by the frontend wizard — does not affect the persistent session registry.
    """
    session = NpxSession(command)
    try:
        await session._start()
        return await session.list_tools()
    except Exception as exc:
        traceback.print_exc()
        raise RuntimeError(f"Failed to introspect '{command}': {exc}") from exc
    finally:
        await session.close()
