"""Package servers that change their tool list at run time.

Some MCP servers (colab-mcp is the motivating one) start with one tool and add
more after an outside event, announcing it with
``notifications/tools/list_changed``.  mcpproxy must notice the notification,
register the new tools under the provider prefix, drop them again when the
server withdraws them, and tell its own client the list changed.
"""
import sys
import textwrap

import pytest
from fastmcp import Client
from mcp import types as mcp_types

import process_runner
import server
import tool_registry

# A stdio MCP server whose "connect" tool adds "run_cell" and whose
# "disconnect" tool removes it, each announcing list_changed before replying.
_DYNAMIC_SERVER = textwrap.dedent(
    """
    import json, sys

    connected = False

    def send(msg):
        sys.stdout.write(json.dumps(msg) + "\\n")
        sys.stdout.flush()

    def tool(name):
        return {"name": name, "description": name + " tool",
                "inputSchema": {"type": "object",
                                "properties": {"code": {"type": "string"}}}}

    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        method, rid = msg["method"], msg["id"]
        if method == "tools/list":
            names = ["connect", "disconnect"] + (["run_cell"] if connected else [])
            send({"jsonrpc": "2.0", "id": rid,
                  "result": {"tools": [tool(n) for n in names]}})
        elif method == "tools/call":
            name = msg["params"]["name"]
            if name in ("connect", "disconnect"):
                connected = name == "connect"
                send({"jsonrpc": "2.0",
                      "method": "notifications/tools/list_changed"})
                text = "true"
            else:
                text = "ran " + msg["params"]["arguments"].get("code", "")
            send({"jsonrpc": "2.0", "id": rid,
                  "result": {"content": [{"type": "text", "text": text}]}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
    """
)


@pytest.fixture()
def dynamic_provider(tmp_path):
    script = tmp_path / "dynamic_server.py"
    script.write_text(_DYNAMIC_SERVER)
    command = f"{sys.executable} {script}"
    spec = {
        "_config_path": str(tmp_path / "dyn.yaml"),
        "package": {"command": command},
        "tools": [
            {"name": "connect", "description": "connect",
             "input_schema": {"type": "object", "properties": {}}},
            {"name": "disconnect", "description": "disconnect",
             "input_schema": {"type": "object", "properties": {}}},
        ],
    }
    server.register_provider(spec)
    yield command
    for name in ("dyn__connect", "dyn__disconnect", "dyn__run_cell"):
        try:
            server.mcp.local_provider.remove_tool(name)
        except Exception:
            pass
        tool_registry.unregister(name)
    server._runtime_tools.pop("dyn", None)


async def _close_sessions(command):
    for key, session in list(process_runner._sessions.items()):
        if key[0] == command:
            await session.close()
            del process_runner._sessions[key]


class TestNotificationIsRecorded:
    @pytest.mark.asyncio
    async def test_list_changed_sets_the_flag(self, tmp_path):
        script = tmp_path / "dynamic_server.py"
        script.write_text(_DYNAMIC_SERVER)
        session = process_runner.ProcessSession(f"{sys.executable} {script}")
        try:
            await session._start()
            assert session.tools_changed is False
            result = await session.call_tool("connect", {})
            assert result == {"ok": True, "result": True}
            assert session.tools_changed is True
        finally:
            await session.close()

    @pytest.mark.asyncio
    async def test_other_notifications_leave_it_alone(self, tmp_path):
        script = tmp_path / "dynamic_server.py"
        script.write_text(_DYNAMIC_SERVER)
        session = process_runner.ProcessSession(f"{sys.executable} {script}")
        try:
            await session._start()
            await session.call_tool("run_cell", {"code": "1"})
            assert session.tools_changed is False
        finally:
            await session.close()


class TestRuntimeTools:
    @pytest.mark.asyncio
    async def test_new_tools_are_registered_and_announced(self, dynamic_provider):
        seen = []

        async def handler(message):
            if isinstance(message, mcp_types.ToolListChangedNotification):
                seen.append(message)

        try:
            async with Client(server.mcp, message_handler=handler) as client:
                names = {t.name for t in await client.list_tools()}
                assert "dyn__run_cell" not in names

                await client.call_tool("dyn__connect", {})
                assert seen, "client was not told the tool list changed"
                names = {t.name for t in await client.list_tools()}
                assert "dyn__run_cell" in names
                assert tool_registry.get("dyn__run_cell") is not None

                result = await client.call_tool("dyn__run_cell", {"code": "x = 1"})
                assert "ran x = 1" in str(result.content)
        finally:
            await _close_sessions(dynamic_provider)

    @pytest.mark.asyncio
    async def test_withdrawn_tools_are_removed_but_declared_ones_stay(
        self, dynamic_provider
    ):
        try:
            async with Client(server.mcp) as client:
                await client.call_tool("dyn__connect", {})
                await client.call_tool("dyn__disconnect", {})
                names = {t.name for t in await client.list_tools()}
                assert "dyn__run_cell" not in names
                assert {"dyn__connect", "dyn__disconnect"} <= names
                assert tool_registry.get("dyn__run_cell") is None
        finally:
            await _close_sessions(dynamic_provider)

    @pytest.mark.asyncio
    async def test_reconnect_registers_the_tool_again(self, dynamic_provider):
        try:
            async with Client(server.mcp) as client:
                await client.call_tool("dyn__connect", {})
                await client.call_tool("dyn__disconnect", {})
                await client.call_tool("dyn__connect", {})
                names = {t.name for t in await client.list_tools()}
                assert "dyn__run_cell" in names
        finally:
            await _close_sessions(dynamic_provider)
