"""colab_mcp_launcher.py: opening the Colab tab in a browser over CDP.

colab-mcp calls ``webbrowser.open_new(<Colab URL>)`` and then waits for the
page to connect.  With ``COLAB_MCP_BROWSER_CDP`` set, the launcher sends that
URL to a Chromium remote-debugging endpoint instead of doing nothing.  These
tests run the launcher against a fake CDP server; colab-mcp itself is stubbed,
because it needs Python 3.13 and is not installed in the test environment.
"""
import http.server
import importlib.util
import json
import sys
import threading
import types
import urllib.parse
import webbrowser
from pathlib import Path

import pytest
import websockets
from websockets.sync.server import serve as ws_serve

LAUNCHER = Path(__file__).resolve().parent.parent / "colab_mcp_launcher.py"
COLAB_URL = (
    "https://colab.research.google.com/notebooks/empty.ipynb"
    "#mcpProxyToken=secret-token-123&mcpProxyPort=8766"
)


class _FakeCDP(http.server.BaseHTTPRequestHandler):
    requests: list = []
    status = 200
    close_status = 200
    next_id = 0
    ws_url = None

    def _handle(self):
        type(self).requests.append((self.command, self.path))
        if self.path.startswith("/json/close/") and type(self).close_status != 200:
            self.send_response(type(self).close_status)
            self.end_headers()
            return
        if type(self).status != 200:
            self.send_response(type(self).status)
            self.end_headers()
            return
        if self.path.startswith("/json/new?"):
            type(self).next_id += 1
            target = {"id": f"T{type(self).next_id}", "type": "page"}
            if type(self).ws_url:
                target["webSocketDebuggerUrl"] = type(self).ws_url
            body = json.dumps(target)
        else:
            body = "Target is closing"
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_PUT = _handle

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_cdp():
    _FakeCDP.requests = []
    _FakeCDP.status = 200
    _FakeCDP.close_status = 200
    _FakeCDP.next_id = 0
    _FakeCDP.ws_url = None
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeCDP)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", _FakeCDP
    httpd.shutdown()
    httpd.server_close()


def _load_launcher(monkeypatch, cdp, notebook=None, auto_connect=None, auto_timeout=None):
    """Import the launcher with colab-mcp stubbed; undo its global patches after."""
    for name, value in (("COLAB_MCP_AUTO_CONNECT", auto_connect),
                        ("COLAB_MCP_AUTO_CONNECT_TIMEOUT", auto_timeout)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    if notebook is None:
        monkeypatch.delenv("COLAB_MCP_NOTEBOOK_URL", raising=False)
    else:
        monkeypatch.setenv("COLAB_MCP_NOTEBOOK_URL", notebook)
    if cdp is None:
        monkeypatch.delenv("COLAB_MCP_BROWSER_CDP", raising=False)
    else:
        monkeypatch.setenv("COLAB_MCP_BROWSER_CDP", cdp)

    class _Server:
        async def __aenter__(self):
            return self

    colab_mcp = types.ModuleType("colab_mcp")
    colab_mcp.mcp = types.SimpleNamespace(tool=lambda **kw: (lambda fn: fn))
    colab_mcp.main = lambda: None
    wss = types.ModuleType("colab_mcp.websocket_server")
    wss.ColabWebSocketServer = _Server
    wss.COLAB = "https://colab.research.google.com"
    wss.SCRATCH_PATH = "/notebooks/empty.ipynb"
    colab_mcp.websocket_server = wss
    monkeypatch.setitem(sys.modules, "colab_mcp", colab_mcp)
    monkeypatch.setitem(sys.modules, "colab_mcp.websocket_server", wss)
    for name in ("open", "open_new"):
        monkeypatch.setattr(webbrowser, name, getattr(webbrowser, name))
    monkeypatch.setattr(websockets, "serve", websockets.serve)

    spec = importlib.util.spec_from_file_location("colab_mcp_launcher_test", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_without_cdp_nothing_is_opened(monkeypatch, fake_cdp):
    _, handler = fake_cdp
    _load_launcher(monkeypatch, None)
    assert webbrowser.open_new(COLAB_URL) is False
    assert webbrowser.open(COLAB_URL) is False
    assert handler.requests == []


def test_cdp_opens_the_url_with_its_fragment(monkeypatch, fake_cdp):
    base, handler = fake_cdp
    _load_launcher(monkeypatch, base)
    assert webbrowser.open_new(COLAB_URL) is True
    assert len(handler.requests) == 1
    method, path = handler.requests[0]
    assert method == "PUT"
    route, _, query = path.partition("?")
    assert route == "/json/new"
    # Every reserved character is encoded, so the #token fragment travels
    # inside the query instead of being cut off as the request's fragment.
    assert "#" not in path and "&" not in query
    assert urllib.parse.unquote(query) == COLAB_URL


def test_trailing_slash_in_endpoint_is_ignored(monkeypatch, fake_cdp):
    base, handler = fake_cdp
    _load_launcher(monkeypatch, base + "/")
    assert webbrowser.open(COLAB_URL) is True
    assert handler.requests[0][1].startswith("/json/new?")


def test_second_open_closes_the_first_tab(monkeypatch, fake_cdp):
    base, handler = fake_cdp
    _load_launcher(monkeypatch, base)
    assert webbrowser.open_new(COLAB_URL) is True
    assert webbrowser.open_new(COLAB_URL) is True
    paths = [path for _, path in handler.requests]
    assert paths[1] == "/json/close/T1"
    assert paths[2].startswith("/json/new?")
    assert len(paths) == 3


@pytest.mark.parametrize("status", [500, 404])
def test_cdp_error_returns_false_without_leaking_token(monkeypatch, fake_cdp, capsys, status):
    base, handler = fake_cdp
    handler.status = status
    _load_launcher(monkeypatch, base)
    assert webbrowser.open_new(COLAB_URL) is False
    err = capsys.readouterr().err
    assert "could not open the Colab tab" in err
    assert "secret-token-123" not in err


def test_unreachable_cdp_returns_false(monkeypatch, capsys):
    _load_launcher(monkeypatch, "http://127.0.0.1:9")
    assert webbrowser.open_new(COLAB_URL) is False
    assert "secret-token-123" not in capsys.readouterr().err


def test_connection_url_tool_is_unchanged(monkeypatch):
    launcher = _load_launcher(monkeypatch, None)
    assert "not started" in launcher.get_colab_connection_url()
    launcher._servers.append(types.SimpleNamespace(token="tok", port=8766))
    assert launcher.get_colab_connection_url() == (
        "https://colab.research.google.com/notebooks/empty.ipynb"
        "#mcpProxyToken=tok&mcpProxyPort=8766"
    )


GPU_NOTEBOOK = (
    "https://colab.research.google.com/github/example/repo/blob/main/assets/colab-gpu-t4.ipynb"
)


def test_notebook_url_replaces_the_empty_notebook_and_keeps_the_fragment(monkeypatch, fake_cdp):
    base, handler = fake_cdp
    launcher = _load_launcher(monkeypatch, base, notebook=GPU_NOTEBOOK)
    assert webbrowser.open_new(COLAB_URL) is True
    opened = urllib.parse.unquote(handler.requests[0][1].partition("?")[2])
    assert opened == GPU_NOTEBOOK + "#mcpProxyToken=secret-token-123&mcpProxyPort=8766"
    launcher._servers.append(types.SimpleNamespace(token="tok", port=8766))
    assert launcher.get_colab_connection_url() == (
        GPU_NOTEBOOK + "#mcpProxyToken=tok&mcpProxyPort=8766"
    )


def test_notebook_url_drops_its_own_fragment(monkeypatch, fake_cdp):
    base, handler = fake_cdp
    _load_launcher(monkeypatch, base, notebook=GPU_NOTEBOOK + "#old=1")
    assert webbrowser.open_new(COLAB_URL) is True
    opened = urllib.parse.unquote(handler.requests[0][1].partition("?")[2])
    assert opened == GPU_NOTEBOOK + "#mcpProxyToken=secret-token-123&mcpProxyPort=8766"


def test_template_notebook_asks_for_a_t4_gpu():
    notebook = json.loads((LAUNCHER.parent / "assets" / "colab-gpu-t4.ipynb").read_text())
    assert notebook["nbformat"] == 4
    assert notebook["metadata"]["accelerator"] == "GPU"
    assert notebook["metadata"]["colab"]["gpuType"] == "T4"


def test_failed_close_is_retried_on_the_next_open(monkeypatch, fake_cdp):
    base, handler = fake_cdp
    _load_launcher(monkeypatch, base)
    assert webbrowser.open_new(COLAB_URL) is True  # opens T1
    handler.close_status = 500
    assert webbrowser.open_new(COLAB_URL) is True  # close T1 fails, opens T2
    handler.close_status = 200
    assert webbrowser.open_new(COLAB_URL) is True  # closes T1 and T2, opens T3
    closes = [path for _, path in handler.requests if path.startswith("/json/close/")]
    assert closes == ["/json/close/T1", "/json/close/T1", "/json/close/T2"]


def test_tab_already_gone_is_forgotten(monkeypatch, fake_cdp):
    base, handler = fake_cdp
    _load_launcher(monkeypatch, base)
    assert webbrowser.open_new(COLAB_URL) is True  # T1
    handler.close_status = 404  # someone closed it by hand
    assert webbrowser.open_new(COLAB_URL) is True  # T2
    handler.close_status = 200
    assert webbrowser.open_new(COLAB_URL) is True
    closes = [path for _, path in handler.requests if path.startswith("/json/close/")]
    assert closes == ["/json/close/T1", "/json/close/T2"]


@pytest.fixture
def fake_page():
    """A fake CDP page WebSocket that answers Runtime.evaluate with scripted values."""
    state = {"replies": [], "expressions": []}

    def handler(conn):
        for raw in conn:
            msg = json.loads(raw)
            assert msg["method"] == "Runtime.evaluate"
            state["expressions"].append(msg["params"]["expression"])
            value = state["replies"].pop(0) if state["replies"] else "waiting"
            conn.send(json.dumps({"id": msg["id"], "result": {"result": {"type": "string", "value": value}}}))

    server = ws_serve(handler, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"ws://127.0.0.1:{server.socket.getsockname()[1]}/devtools/page/T1"
    yield state
    server.shutdown()


def _join_clicker(launcher):
    assert launcher._clickers, "no consent clicker was started"
    launcher._clickers[-1].join(timeout=15)
    assert not launcher._clickers[-1].is_alive()


def test_auto_connect_off_by_default(monkeypatch, fake_cdp, fake_page):
    base, handler = fake_cdp
    handler.ws_url = fake_page["url"]
    launcher = _load_launcher(monkeypatch, base)
    assert webbrowser.open_new(COLAB_URL) is True
    assert launcher._clickers == []
    assert fake_page["expressions"] == []


def test_auto_connect_clicks_connect_once(monkeypatch, fake_cdp, fake_page, capsys):
    base, handler = fake_cdp
    handler.ws_url = fake_page["url"]
    fake_page["replies"] = ["waiting", "waiting", "clicked"]
    launcher = _load_launcher(monkeypatch, base, auto_connect="1")
    assert webbrowser.open_new(COLAB_URL) is True
    _join_clicker(launcher)
    assert len(fake_page["expressions"]) == 3
    expr = fake_page["expressions"][0]
    # Only Colab's own host, only that dialog, only its Connect button.
    assert '"colab.research.google.com"' in expr
    assert "Connect to a local Colab MCP server" in expr
    assert "md-filled-button" in expr and '=== "Connect"' in expr
    err = capsys.readouterr().err
    assert "clicked Connect" in err and "secret-token-123" not in err


def test_auto_connect_stops_on_another_host(monkeypatch, fake_cdp, fake_page, capsys):
    base, handler = fake_cdp
    handler.ws_url = fake_page["url"]
    fake_page["replies"] = ["wrong-host"]
    launcher = _load_launcher(monkeypatch, base, auto_connect="1")
    assert webbrowser.open_new(COLAB_URL) is True
    _join_clicker(launcher)
    assert len(fake_page["expressions"]) == 1
    assert "not a Colab page" in capsys.readouterr().err


def test_auto_connect_times_out_cleanly(monkeypatch, fake_cdp, fake_page, capsys):
    base, handler = fake_cdp
    handler.ws_url = fake_page["url"]
    launcher = _load_launcher(monkeypatch, base, auto_connect="1", auto_timeout="2")
    assert webbrowser.open_new(COLAB_URL) is True
    _join_clicker(launcher)
    err = capsys.readouterr().err
    assert "no Colab consent dialog" in err and "secret-token-123" not in err


def test_auto_connect_needs_a_page_socket(monkeypatch, fake_cdp, capsys):
    base, _ = fake_cdp  # /json/new answers without webSocketDebuggerUrl
    launcher = _load_launcher(monkeypatch, base, auto_connect="1")
    assert webbrowser.open_new(COLAB_URL) is True
    assert launcher._clickers == []
    assert "no page socket" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "soon"])
def test_bad_auto_connect_timeout_falls_back(monkeypatch, value):
    launcher = _load_launcher(monkeypatch, None, auto_connect="1", auto_timeout=value)
    assert launcher.AUTO_CONNECT_TIMEOUT == 45


def test_finished_clickers_are_dropped(monkeypatch, fake_cdp, fake_page):
    base, handler = fake_cdp
    handler.ws_url = fake_page["url"]
    fake_page["replies"] = ["clicked", "clicked"]
    launcher = _load_launcher(monkeypatch, base, auto_connect="1")
    assert webbrowser.open_new(COLAB_URL) is True
    _join_clicker(launcher)
    assert webbrowser.open_new(COLAB_URL) is True
    _join_clicker(launcher)
    assert len(launcher._clickers) == 1
