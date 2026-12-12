"""Run Google's colab-mcp server inside the mcpproxy container.

colab-mcp (https://github.com/googlecolab/colab-mcp) expects to run on the
same machine as a signed-in desktop browser.  It opens a WebSocket on a random
localhost port and calls ``webbrowser.open`` with a Colab URL that carries the
port and a one-time token; the Colab page then connects back to that socket.
None of that works in a container, so this launcher changes three things and
then starts colab-mcp unchanged:

* the WebSocket listens on a fixed port (``COLAB_MCP_PORT``, default 8766) on
  ``COLAB_MCP_BIND`` (default ``0.0.0.0``, so a port published from the
  container reaches it).  Publish it on the host's loopback only, for example
  ``-p 127.0.0.1:8766:8766``, and reach it from the browser's machine through
  an SSH tunnel that uses the same port number on both ends.
* ``webbrowser.open`` does nothing: there is no browser in the container.
  If ``COLAB_MCP_BROWSER_CDP`` names a Chromium remote-debugging endpoint
  (for example ``http://127.0.0.1:9222``, a browser container sharing this
  container's network namespace), the URL is opened there instead, so the
  Colab page connects with no one opening it by hand.
* ``COLAB_MCP_NOTEBOOK_URL`` (optional) replaces Colab's empty scratch notebook
  with another Colab notebook URL, for example a Drive copy of
  ``assets/colab-gpu-t4.ipynb`` in this repository, whose metadata asks for a
  T4 GPU runtime.  The connection fragment is kept.  Notebooks opened from
  GitHub show Colab's "not authored by Google" warning and run nothing until a
  person accepts it, so use a notebook in Drive.
* ``COLAB_MCP_AUTO_CONNECT=1`` (optional, with ``COLAB_MCP_BROWSER_CDP``) also
  clicks Connect in Colab's "Connect to a local Colab MCP server" consent
  dialog in the tab it opened, so no one has to.  It skips that consent click,
  so use it only with a browser you control.
* a new tool, ``get_colab_connection_url``, returns the URL to open instead.

colab-mcp's own checks still apply: the socket accepts only the Colab origins,
requires the token, and takes one connection at a time.

This file needs colab-mcp's own environment (Python 3.13+), so the provider
YAML runs it with ``uv run``, for example::

    uv run --no-project --python 3.13 \\
        --with git+https://github.com/googlecolab/colab-mcp@v1.0.2 \\
        python /app/colab_mcp_launcher.py
"""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

import websockets

import colab_mcp
from colab_mcp import websocket_server

BIND = os.environ.get("COLAB_MCP_BIND", "0.0.0.0")
PORT = int(os.environ.get("COLAB_MCP_PORT", "8766"))
BROWSER_CDP = os.environ.get("COLAB_MCP_BROWSER_CDP", "").rstrip("/")
# A notebook to open instead of Colab's empty scratch notebook, for example one
# whose metadata asks for a GPU runtime.  The connection fragment is kept.
NOTEBOOK_URL = os.environ.get("COLAB_MCP_NOTEBOOK_URL", "").split("#")[0]


# With COLAB_MCP_AUTO_CONNECT=1, the launcher also clicks Connect in Colab's
# consent dialog ("Connect to a local Colab MCP server") in the tab it opened.
# This skips the consent click a person would otherwise make; turn it on only
# for a browser you control.
AUTO_CONNECT = os.environ.get("COLAB_MCP_AUTO_CONNECT", "") == "1"
try:
    AUTO_CONNECT_TIMEOUT = float(os.environ.get("COLAB_MCP_AUTO_CONNECT_TIMEOUT") or 45)
except ValueError:
    AUTO_CONNECT_TIMEOUT = 45.0  # not a number: keep the default rather than fail to start

# Runs in the opened tab.  It acts only on Colab's own host, only on that open
# dialog, and only on its single "Connect" button; anything else is left alone.
_CLICK_CONNECT_JS = """(() => {
  if (location.protocol === "about:") return "waiting";
  if (location.hostname !== "colab.research.google.com") return "wrong-host";
  const dialogs = [...document.querySelectorAll("md-dialog")].filter((d) =>
    d.open && (d.innerText || "").replace(/\\s+/g, " ").trim()
      .startsWith("Connect to a local Colab MCP server"));
  if (dialogs.length !== 1) return "waiting";
  const buttons = [...dialogs[0].querySelectorAll("md-filled-button")].filter((b) =>
    (b.textContent || "").trim() === "Connect");
  if (buttons.length !== 1) return "waiting";
  buttons[0].click();
  return "clicked";
})()"""

# Consent clickers started by this launcher (kept so tests can wait for them).
_clickers: list = []


def _click_connect(page_ws_url):
    """Click Connect in the consent dialog of one tab, or give up after the timeout."""
    from websockets.sync.client import connect

    deadline = time.monotonic() + AUTO_CONNECT_TIMEOUT
    message_id = 0
    while time.monotonic() < deadline:
        try:
            with connect(page_ws_url, open_timeout=5, max_size=None) as ws:
                while time.monotonic() < deadline:
                    message_id += 1
                    ws.send(json.dumps({
                        "id": message_id,
                        "method": "Runtime.evaluate",
                        "params": {"expression": _CLICK_CONNECT_JS, "returnByValue": True},
                    }))
                    while True:
                        reply = json.loads(ws.recv(timeout=5))
                        if reply.get("id") == message_id:
                            break
                    value = reply.get("result", {}).get("result", {}).get("value")
                    if value == "clicked":
                        print("colab-mcp: clicked Connect in the Colab consent dialog", file=sys.stderr)
                        return
                    if value == "wrong-host":
                        print("colab-mcp: the opened tab is not a Colab page; not clicking", file=sys.stderr)
                        return
                    time.sleep(1)
        except Exception:
            time.sleep(1)  # the page may be navigating; try again until the deadline
    print("colab-mcp: no Colab consent dialog to click before the timeout", file=sys.stderr)


def _with_notebook(url):
    """Return *url* pointing at NOTEBOOK_URL, keeping its #connection fragment."""
    if not NOTEBOOK_URL or "#" not in url:
        return url
    return f"{NOTEBOOK_URL}#{url.split('#', 1)[1]}"

_servers: list = []
_serve = websockets.serve


def _serve_on_fixed_port(*args, **kwargs):
    kwargs["host"] = BIND
    kwargs["port"] = PORT
    return _serve(*args, **kwargs)


websockets.serve = _serve_on_fixed_port

_enter = websocket_server.ColabWebSocketServer.__aenter__


async def _remember_server(self):
    result = await _enter(self)
    _servers.append(self)
    return result


websocket_server.ColabWebSocketServer.__aenter__ = _remember_server

# Ids of the tabs this launcher opened over CDP, closed on the next open.
_opened_tab: list = []


def _open_in_cdp_browser(url, *args, **kwargs):
    """Open *url* in the browser at BROWSER_CDP; return True if a tab opened.

    colab-mcp calls this from its event loop, so each CDP request has a short
    timeout (2 s); the endpoint is on loopback and answers at once or refuses.

    Without BROWSER_CDP there is no browser here, and the agent asks for the
    URL with get_colab_connection_url instead.  Errors never mention the URL,
    because it carries the connection token.
    """
    if not BROWSER_CDP:
        return False
    # colab-mcp takes one connection at a time; close the tabs opened before.
    # A tab that is already gone (404) is forgotten; any other failure keeps
    # its id so the next open tries again.
    for tab in list(_opened_tab):
        try:
            urllib.request.urlopen(f"{BROWSER_CDP}/json/close/{tab}", timeout=2).close()
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                continue
        except Exception:
            continue
        _opened_tab.remove(tab)
    # Encode every reserved character, so the #token fragment stays inside the
    # query string; Chromium decodes it back into the URL of the new tab.
    request = urllib.request.Request(
        f"{BROWSER_CDP}/json/new?{urllib.parse.quote(_with_notebook(url), safe='')}",
        method="PUT",
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            target = json.load(response)
        _opened_tab.append(target["id"])
    except Exception as exc:
        print(
            f"colab-mcp: could not open the Colab tab through CDP: {type(exc).__name__}",
            file=sys.stderr,
        )
        return False
    if AUTO_CONNECT:
        page_ws_url = target.get("webSocketDebuggerUrl")
        if page_ws_url:
            _clickers[:] = [c for c in _clickers if c.is_alive()]
            clicker = threading.Thread(target=_click_connect, args=(page_ws_url,), daemon=True)
            _clickers.append(clicker)
            clicker.start()
        else:
            print("colab-mcp: CDP returned no page socket; not clicking Connect", file=sys.stderr)
    return True


webbrowser.open_new = _open_in_cdp_browser
webbrowser.open = _open_in_cdp_browser


@colab_mcp.mcp.tool(
    name="get_colab_connection_url",
    description=(
        "Returns the Colab URL that connects a browser tab to this server. "
        "Give it to the user to open in a browser signed in to Google, with an "
        "SSH tunnel forwarding the port named in the URL to the mcpproxy host. "
        "Not needed when a browser container is configured: then "
        "open_colab_browser_connection opens the tab itself. "
        "Then call open_colab_browser_connection, which waits up to 60 seconds "
        "for the tab to connect and unlocks the notebook tools. The URL holds a "
        "one-time token: do not store or log it."
    ),
)
def get_colab_connection_url() -> str:
    if not _servers:
        return "colab-mcp has not started its WebSocket server yet; try again."
    wss = _servers[-1]
    return _with_notebook(
        f"{websocket_server.COLAB}{websocket_server.SCRATCH_PATH}"
        f"#mcpProxyToken={wss.token}&mcpProxyPort={wss.port}"
    )


if __name__ == "__main__":
    colab_mcp.main()
