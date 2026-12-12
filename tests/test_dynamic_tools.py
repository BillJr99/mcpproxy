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
                # A notification that is not list_changed must not trigger a refresh.
                send({"jsonrpc": "2.0", "method": "notifications/message",
                      "params": {"level": "info", "data": "running"}})
                text = "ran " + msg["params"]["arguments"].get("code", "")
            send({"jsonrpc": "2.0", "id": rid,
                  "result": {"content": [{"type": "text", "text": text}]}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
    """
)


def _register(tmp_path, extra_tools=()):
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
            *extra_tools,
        ],
    }
    server.register_provider(spec)
    return command


def _unregister_all():
    for name in ("dyn__connect", "dyn__disconnect", "dyn__run_cell"):
        try:
            server.mcp.local_provider.remove_tool(name)
        except Exception:
            pass
        tool_registry.unregister(name)
    server._runtime_tools.pop("dyn", None)
    server._disabled_tools.pop("dyn", None)


@pytest.fixture()
def dynamic_provider(tmp_path):
    command = _register(tmp_path)
    yield command
    _unregister_all()


@pytest.fixture()
def provider_with_disabled_run_cell(tmp_path):
    command = _register(tmp_path, [
        {"name": "run_cell", "description": "run", "enabled": False,
         "input_schema": {"type": "object", "properties": {}}},
    ])
    yield command
    _unregister_all()


async def _kill_and_settle(session):
    """Kill the server process and let the old stdout reader finish with it."""
    session.kill()
    await session._proc.wait()
    try:
        await session._stdout_task
    except Exception:
        pass


def _session_for(command):
    return next(s for k, s in process_runner._sessions.items() if k[0] == command)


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

    @pytest.mark.asyncio
    async def test_a_failed_refresh_is_retried_on_the_next_call(
        self, dynamic_provider, monkeypatch
    ):
        try:
            async with Client(server.mcp) as client:
                await client.call_tool("dyn__disconnect", {})  # spawns the session
                session = _session_for(dynamic_provider)
                real_list = session.list_tools
                calls = {"n": 0}

                async def flaky_list():
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise RuntimeError("transient")
                    return await real_list()

                monkeypatch.setattr(session, "list_tools", flaky_list)
                await client.call_tool("dyn__connect", {})
                assert session.tools_changed is True
                await client.call_tool("dyn__connect", {})
                names = {t.name for t in await client.list_tools()}
                assert "dyn__run_cell" in names
        finally:
            await _close_sessions(dynamic_provider)

    @pytest.mark.asyncio
    async def test_tools_disabled_in_yaml_stay_off(self, provider_with_disabled_run_cell):
        try:
            async with Client(server.mcp) as client:
                await client.call_tool("dyn__connect", {})
                names = {t.name for t in await client.list_tools()}
                assert "dyn__run_cell" not in names
        finally:
            await _close_sessions(provider_with_disabled_run_cell)

    @pytest.mark.asyncio
    async def test_runtime_tools_are_rechecked_after_a_respawn(self, dynamic_provider):
        try:
            async with Client(server.mcp) as client:
                await client.call_tool("dyn__connect", {})
                session = _session_for(dynamic_provider)
                # The server process dies; the respawned one starts without run_cell.
                await _kill_and_settle(session)
                await client.call_tool("dyn__disconnect", {})
                names = {t.name for t in await client.list_tools()}
                assert "dyn__run_cell" not in names
                # A respawn with no announcement still drops what the new process lacks.
                await client.call_tool("dyn__connect", {})
                await _kill_and_settle(session)
                await client.call_tool("dyn__run_cell", {"code": "1"})
                names = {t.name for t in await client.list_tools()}
                assert "dyn__run_cell" not in names
        finally:
            await _close_sessions(dynamic_provider)


class TestNotificationDelivery:
    @pytest.mark.asyncio
    async def test_a_failed_client_notice_does_not_skip_the_broadcast(
        self, dynamic_provider, monkeypatch
    ):
        broadcasts = []

        async def record_broadcast():
            broadcasts.append(1)

        class BrokenCtx:
            async def send_notification(self, notification):
                raise RuntimeError("client went away")

        monkeypatch.setattr(server.mcp, "notify_tools_changed", record_broadcast)
        session = process_runner.get_session(dynamic_provider)
        try:
            await session.call_tool("connect", {})
            await server.refresh_process_tools(
                "dyn", session, dynamic_provider, None, None, BrokenCtx()
            )
            assert broadcasts == [1]
            assert tool_registry.get("dyn__run_cell") is not None
        finally:
            await _close_sessions(dynamic_provider)

    @pytest.mark.asyncio
    async def test_concurrent_refreshes_register_each_tool_once(self, dynamic_provider):
        import asyncio

        session = process_runner.get_session(dynamic_provider)
        try:
            await session.call_tool("connect", {})
            await asyncio.gather(*[
                server.refresh_process_tools("dyn", session, dynamic_provider, None, None, None)
                for _ in range(5)
            ])
            assert server._runtime_tools["dyn"] == {"dyn__run_cell"}
            tools = await server.mcp.list_tools()
            assert [t.name for t in tools].count("dyn__run_cell") == 1
        finally:
            await _close_sessions(dynamic_provider)


class TestPartialSyncFailures:
    @pytest.mark.asyncio
    async def test_a_failed_registration_is_retried_on_the_next_call(
        self, dynamic_provider, monkeypatch
    ):
        real_register = server.register_tool
        calls = {"n": 0}

        def flaky_register(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient")
            return real_register(*args, **kwargs)

        try:
            async with Client(server.mcp) as client:
                monkeypatch.setattr(server, "register_tool", flaky_register)
                await client.call_tool("dyn__connect", {})
                session = _session_for(dynamic_provider)
                assert session.tools_changed is True
                await client.call_tool("dyn__disconnect", {})  # flag set again anyway
                await client.call_tool("dyn__connect", {})
                names = {t.name for t in await client.list_tools()}
                assert "dyn__run_cell" in names
        finally:
            await _close_sessions(dynamic_provider)

    @pytest.mark.asyncio
    async def test_a_stale_entry_does_not_block_other_removals(self, dynamic_provider):
        try:
            async with Client(server.mcp) as client:
                await client.call_tool("dyn__connect", {})
                # A runtime entry FastMCP no longer holds, sorted before run_cell.
                server._runtime_tools["dyn"].add("dyn__aaa_gone")
                await client.call_tool("dyn__disconnect", {})
                names = {t.name for t in await client.list_tools()}
                assert "dyn__run_cell" not in names
                assert server._runtime_tools["dyn"] == set()
        finally:
            await _close_sessions(dynamic_provider)

    @pytest.mark.asyncio
    async def test_midway_sync_failure_stays_retryable(self, dynamic_provider, monkeypatch):
        # Two new tools in one sync; the second registration blows up halfway.
        session = process_runner.get_session(dynamic_provider)
        server._runtime_generation.pop("dyn", None)
        try:
            await session.call_tool("connect", {})
            real_list = session.list_tools

            async def two_new_tools():
                tools = await real_list()
                extra = dict(tools[0])
                extra["name"] = "run_cell2"
                return tools + [extra]

            monkeypatch.setattr(session, "list_tools", two_new_tools)
            real_register = server.register_tool
            calls = {"n": 0}

            def boom_on_second(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("midway boom")
                return real_register(*args, **kwargs)

            monkeypatch.setattr(server, "register_tool", boom_on_second)
            with pytest.raises(RuntimeError):
                await server.refresh_process_tools(
                    "dyn", session, dynamic_provider, None, None, None
                )
            assert session.tools_changed is True
            assert server._runtime_generation.get("dyn") is None
            # The retry registers what is missing and commits the generation.
            monkeypatch.setattr(server, "register_tool", real_register)
            await server.refresh_process_tools(
                "dyn", session, dynamic_provider, None, None, None
            )
            assert tool_registry.get("dyn__run_cell") is not None
            assert tool_registry.get("dyn__run_cell2") is not None
            assert server._runtime_generation.get("dyn") == session.generation
        finally:
            tool_registry.unregister("dyn__run_cell2")
            try:
                server.mcp.local_provider.remove_tool("dyn__run_cell2")
            except Exception:
                pass
            server._runtime_generation.pop("dyn", None)
            await _close_sessions(dynamic_provider)
