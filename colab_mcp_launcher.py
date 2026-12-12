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
* a new tool, ``get_colab_connection_url``, returns the URL to open instead.

colab-mcp's own checks still apply: the socket accepts only the Colab origins,
requires the token, and takes one connection at a time.

This file needs colab-mcp's own environment (Python 3.13+), so the provider
YAML runs it with ``uv run``, for example::

    uv run --no-project --python 3.13 \\
        --with git+https://github.com/googlecolab/colab-mcp@v1.0.2 \\
        python /app/colab_mcp_launcher.py
"""

import os
import webbrowser

import websockets

import colab_mcp
from colab_mcp import websocket_server

BIND = os.environ.get("COLAB_MCP_BIND", "0.0.0.0")
PORT = int(os.environ.get("COLAB_MCP_PORT", "8766"))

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

# No browser here; the agent asks for the URL with get_colab_connection_url.
webbrowser.open_new = lambda *args, **kwargs: False
webbrowser.open = lambda *args, **kwargs: False


@colab_mcp.mcp.tool(
    name="get_colab_connection_url",
    description=(
        "Returns the Colab URL that connects a browser tab to this server. "
        "Give it to the user to open in a browser signed in to Google, with an "
        "SSH tunnel forwarding the port named in the URL to the mcpproxy host. "
        "Then call open_colab_browser_connection, which waits up to 60 seconds "
        "for the tab to connect and unlocks the notebook tools. The URL holds a "
        "one-time token: do not store or log it."
    ),
)
def get_colab_connection_url() -> str:
    if not _servers:
        return "colab-mcp has not started its WebSocket server yet; try again."
    wss = _servers[-1]
    return (
        f"{websocket_server.COLAB}{websocket_server.SCRATCH_PATH}"
        f"#mcpProxyToken={wss.token}&mcpProxyPort={wss.port}"
    )


if __name__ == "__main__":
    colab_mcp.main()
