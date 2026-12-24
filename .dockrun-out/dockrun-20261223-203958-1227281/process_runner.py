"""
process_runner.py — Spawn and talk to any stdio-based MCP server subprocess.

Supports npx, uvx, pip-installed commands, npm-installed binaries, or any other
command that speaks the MCP stdio transport (one JSON-RPC object per line on
stdout, stdin for requests).

Each provider YAML that has a ``package:`` block (instead of a ``code:`` block)
is handled here.

Two use-cases
─────────────
1. Introspection (frontend wizard): spawn → initialize → tools/list → kill.
2. Tool calls (server): one persistent session per command string;
   process is (re-)started on demand and reused across calls.
"""

import asyncio
import atexit
import json
import os
import re
import shlex
import signal
import threading
import traceback
from typing import Any
from urllib.parse import urlparse

from config import read_env_file

# ---------------------------------------------------------------------------
# OAuth-bridge (mcp-remote) support
# ---------------------------------------------------------------------------
#
# Remote, OAuth-protected MCP servers (e.g. the official Asana server at
# https://mcp.asana.com/v2/mcp) are reached through the community `mcp-remote`
# bridge, spawned exactly like any other stdio package provider.  On first run —
# or whenever the cached refresh token has expired or been revoked — mcp-remote
# prints an authorization URL to *stderr* and blocks the MCP `initialize`
# handshake until the user completes the browser OAuth flow.
#
# We scrape that URL out of stderr so the UI can surface a clickable
# "Authorize" link, and we give the handshake a longer, configurable timeout
# so a human has time to finish authorizing.  Once a valid token cache exists
# mcp-remote refreshes silently and none of this is exercised.

# How long (seconds) to wait for the `initialize` response.  Generous by
# default so a first-time interactive OAuth flow can complete; override with
# MCPPROXY_AUTH_INIT_TIMEOUT.
AUTH_INIT_TIMEOUT = float(os.environ.get("MCPPROXY_AUTH_INIT_TIMEOUT", "300"))

# asyncio caps a StreamReader line at 64 KiB.  One MCP JSON-RPC message is one
# line, and an initialize reply or a large tools/list routinely exceeds that —
# readline() then raises ValueError("...chunk is longer than limit") and the
# server is unusable through the proxy.  Raise the ceiling instead.
STREAM_LIMIT = int(os.environ.get("MCPPROXY_STREAM_LIMIT", str(16 * 1024 * 1024)))

# Latest pending authorization URL per spawn command, populated from stderr.
# The UI (same process — the frontend runs as a daemon thread inside the MCP
# server) polls this so it can show the link while a spawn is blocked on auth.
pending_auth_urls: dict[str, str] = {}

# Loopback callback port mcp-remote reported for each spawn command, scraped
# from stderr.  This is what the manual-callback replay aims at: when the
# provider YAML omits the port argument mcp-remote picks one at random and only
# ever announces it here.  Deliberately *not* cleared when a flow completes —
# the port is a durable fact about the command, and whether anything is
# actually listening is answered by a TCP probe, not by membership in this dict.
callback_listener_ports: dict[str, int] = {}

# Commands whose MCP initialize handshake has completed successfully in this
# process. Provider-status APIs use this to distinguish dependency setup from
# a live authenticated remote bridge. No tokens or authorization URLs live in
# this set.
authenticated_commands: set[str] = set()

# Why a command's bridge last failed to start, in words a user can act on.
# A crashed bridge otherwise leaves no trace in the UI at all: setup succeeded
# (handlers are just closures), so the provider reports "ready" and the real
# cause reaches only the server's stdout.
bridge_errors: dict[str, str] = {}

# Commands with a spawn in flight, guarded by a plain threading.Lock because
# the startup warm-up runs asyncio.run on its own thread while the UI runs a
# different loop.  Two bridges for one remote server share mcp-remote's on-disk
# PKCE verifier and overwrite each other, so the callback for the first flow
# then fails with "code_verifier does not match".
_spawning: set[str] = set()
_spawn_lock = threading.Lock()

# Trailing sentence punctuation is not part of the URL — "visit https://x/auth."
# used to yield a link with the full stop attached, which simply does not resolve.
_URL_RE = re.compile(r"https?://[^\s'\"<>]*[^\s'\"<>.,;:!?)\]}]")
# Lines that hint mcp-remote (or a similar bridge) is asking the user to
# authorize.  Matched case-insensitively against each stderr line.
_AUTH_HINT_RE = re.compile(
    r"authoriz|oauth|visit (?:this|the following)|open (?:this|the following)",
    re.IGNORECASE,
)
# "Using specified callback port: 8887" / "Using automatically selected
# callback port: 3334" — mcp-remote announces the loopback listener it is about
# to bind.  Matched on its own, without _AUTH_HINT_RE, because the line need not
# mention authorization at all.
_CALLBACK_PORT_RE = re.compile(
    r"callback (?:server )?port[:\s]+(\d{1,5})(?!\d)", re.IGNORECASE
)
# Lines that satisfy _AUTH_HINT_RE but are not an invitation to visit anything:
# OAuth discovery output ("Discovered authorization server: <issuer>"), warnings,
# and error dumps carrying an errorUri.  Without this the issuer *base* URL gets
# published as the pending authorization URL and the UI offers a dead link.
_AUTH_NOISE_RE = re.compile(
    r"discover(?:ing|ed)|authorization server|error|warning|fatal", re.IGNORECASE
)


# mcp-remote failures a user can actually do something about.  Each entry maps
# a stderr pattern to a sentence naming the remedy; anything unrecognised falls
# back to the last stderr line, so something useful always surfaces.
_FAILURE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"Environment variable '([^']+)' not found for header '([^']+)'"),
        "{0} is not set in the bridge's environment, so the {1} header was sent "
        "empty. Add it to .env and restart, or declare it under the provider's "
        "package.env_keys so it is picked up on the next spawn.",
    ),
    (
        re.compile(r"does not support dynamic client registration", re.IGNORECASE),
        "This server does not support dynamic client registration, so mcp-remote "
        "cannot register itself. Supply a pre-registered client with "
        "--static-oauth-client-info @<file>, or authenticate with a token using "
        "--header instead of OAuth.",
    ),
    (
        re.compile(r"code_verifier does not match", re.IGNORECASE),
        "The callback belonged to a different authorization attempt. Start a "
        "fresh authorization and use the link it produces.",
    ),
    (
        re.compile(r"invalid_client|InvalidClientError", re.IGNORECASE),
        "The OAuth client credentials were rejected. Check the client id and "
        "secret in the file passed to --static-oauth-client-info.",
    ),
)


# `--header Authorization:${TOKEN}` — mcp-remote substitutes ${...} itself,
# inside the child, so the variable has to be in the child's environment.
_HEADER_ENV_RE = re.compile(r"--header[=\s]+([A-Za-z0-9-]+):\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def header_env_vars(command: str) -> list[tuple[str, str]]:
    """Return ``(header_name, env_var)`` for every header the command fills in."""
    return _HEADER_ENV_RE.findall(command)


# Env-var *names* this process is the source of for a spawned server's own
# credentials.  mcp-remote substitutes these inside the child (see
# check_header_credentials), so they must be in the child only when the provider
# declared them.
# Substrings of a variable name that mark it as a credential.  Deliberately
# narrow: a generic word such as "key" would withhold PATH-ish settings and
# any variable a server happens to name "..._KEY" for its own purposes.
_HEADER_SECRET_HINTS = ("authorization", "api_key", "apikey", "token", "password")

# Config keys whose value is itself an environment-variable name for a secret
# (auth.*, rest.auth.*).  The values are names, never secrets, so reading them
# here stays inside the no-secret-values rule.
_SECRET_NAME_KEYS = (
    "token_env",
    "value_env",
    "client_id_env",
    "client_secret_env",
    "redirect_uri_env",
    "tenant_env",
)

# The proxy's own settings, named by module constants rather than literals so a
# rename cannot silently start withholding something else.  These live in
# os.environ (docker-compose sets several) and belong to the proxy, not a server.
_PROXY_ENV_NAMES = frozenset({
    "MCP_TOOL_CONFIG_DIR", "MCP_ENV_FILE", "MCPPROXY_FILES_DIR", "MCPPROXY_REPOS_DIR",
    "MCPPROXY_REST_AUTH_DIR", "MCPPROXY_OAUTH_REDIRECT_BASE", "MCPPROXY_BUILD_TIMEOUT",
    "MCPPROXY_BACKGROUND_SETUP", "MCPPROXY_ENABLE_DELETEFILE", "MCPPROXY_INIT_RETRY_SECONDS",
    "MCPPROXY_REFRESH_INTERVAL", "MCPPROXY_WARM_REMOTE", "MCPPROXY_STREAM_LIMIT",
    "MCPPROXY_AUTH_INIT_TIMEOUT", "MCPPROXY_CALLBACK_FORWARD_PORTS",
    "MCPPROXY_OAUTH_FLOW_TTL", "MCPPROXY_REST_TIMEOUT", "MCPPROXY_REST_MAX_BYTES",
    "MCPPROXY_REMOTE_CONFIG_DIR", "MCP_SERVER_NAME", "MCP_UI_HOST", "MCP_UI_PORT",
    "MCP_HOST", "MCP_PORT", "COLAB_MCP_BIND", "COLAB_MCP_PORT", "COLAB_MCP_BROWSER_CDP",
    "COLAB_MCP_NOTEBOOK_URL",
})

# Auth blocks mcpproxy reads, at both the provider level and a tool's own.
_AUTH_BLOCKS = ("auth",)


def provider_secret_names(specs: Any) -> set[str]:
    """Environment-variable *names* every loaded provider treats as a secret.

    A code provider's ``secrets.env``, an auth block's ``*_env`` keys, and each
    tool's own ``secrets.env``.  Names only; no value is read or returned.
    """
    names: set[str] = set()
    if not specs:
        return names
    for spec in specs:
        if not isinstance(spec, dict):
            continue
        for block in _AUTH_BLOCKS:
            auth = spec.get(block)
            if isinstance(auth, dict):
                for key in _SECRET_NAME_KEYS:
                    value = str(auth.get(key) or "").strip()
                    if value:
                        names.add(value)
        rest = spec.get("rest")
        if isinstance(rest, dict):
            auth = rest.get("auth")
            if isinstance(auth, dict):
                for key in _SECRET_NAME_KEYS:
                    value = str(auth.get(key) or "").strip()
                    if value:
                        names.add(value)
        for tool in spec.get("tools") or []:
            if not isinstance(tool, dict):
                continue
            secrets_cfg = tool.get("secrets")
            if isinstance(secrets_cfg, dict):
                for value in (secrets_cfg.get("env") or {}).values():
                    value = str(value or "").strip()
                    if value:
                        names.add(value)
    return names


def _loaded_specs() -> Any:
    """The currently loaded provider specs, or None when server.py is absent.

    Imported lazily and defensively: process_runner is also imported on its own
    (tests, the wizard), where there is no registry to consult.
    """
    try:
        import server
    except Exception:  # noqa: BLE001 - no server module in this process
        return None
    loaded = getattr(server, "_loaded_providers", None)
    if not loaded:
        return None
    return [entry[1] for entry in loaded.values()]


def _secret_names_for_spawn(file_keys: set[str]) -> set[str]:
    """Names a spawned server must not receive, from any source we know about.

    Three groups, all names: every key in the env file (the file holds secrets,
    not settings); every name a loaded provider declares as its credential; and
    the proxy's own settings.  A name that *looks* like a credential but is not
    declared anywhere still gets withheld, which is why the provider sees the
    printed list and can declare it.
    """
    names = set(file_keys)
    names |= _PROXY_ENV_NAMES & set(os.environ)
    try:
        names |= provider_secret_names(_loaded_specs())
    except Exception as exc:  # noqa: BLE001 - a bad spec must not break a spawn
        print(f"[mcpproxy] could not collect provider secret names: {type(exc).__name__}", flush=True)
    for name in list(os.environ):
        lowered = name.lower()
        if any(hint in lowered for hint in _HEADER_SECRET_HINTS):
            names.add(name)
    return names


def check_header_credentials(command: str, env: dict[str, str]) -> str | None:
    """Return an actionable complaint about a header credential, or None.

    mcp-remote warns only when a variable is *unset*.  Set-but-empty sends an
    empty header, and a value the shell never unquoted sends the quotes along —
    both of which the server rejects with a 401 that mcp-remote then reports as
    an unrelated OAuth failure.
    """
    for header, var in header_env_vars(command):
        value = env.get(var)
        if value is None:
            return (
                f"{var} is not set, so the {header} header would be sent empty. "
                "Add it to .env and declare it under the provider's package.env_keys."
            )
        if not value.strip():
            return (
                f"{var} is set but empty, so the {header} header carries no "
                "credential. Put the full header value in it."
            )
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            # Quotes in the *file* are correct and often required — a value with
            # a space has to be quoted or the shell that sources .env truncates
            # it. Quotes still present here means they survived unquoting, i.e.
            # the value was quoted twice.
            return (
                f"{var} still has surrounding quotes after parsing, so they "
                f"would be sent as part of the {header} header — the value is "
                "quoted twice. One level of quoting in .env is enough."
            )
    return None


def _classify_failure(lines: list[str], command: str = "") -> str | None:
    """Return an actionable explanation for a bridge failure, if one is known.

    Patterns are tried in table order, not log order, because the last error a
    bridge prints is usually downstream of the real cause.  A missing header
    variable, for instance, makes mcp-remote fall back to OAuth and *then* fail
    on dynamic client registration — reporting that second error would send the
    user off to register a client when all they need is to set the variable.
    """
    for pattern, template in _FAILURE_PATTERNS:
        for line in lines:
            m = pattern.search(line)
            if m:
                if "dynamic client registration" in pattern.pattern and header_env_vars(
                    command
                ):
                    # This bridge does send a credential, so falling back to
                    # OAuth means the server rejected it.  Telling the user to
                    # register an OAuth client would send them the wrong way.
                    names = ", ".join(var for _h, var in header_env_vars(command))
                    return (
                        "The server rejected the credential and fell back to "
                        f"OAuth, which it does not support. Check the value of "
                        f"{names}: it must be the complete header value (for a "
                        "bearer token, including the 'Bearer ' prefix), unexpired, "
                        "and scoped for this server."
                    )
                return template.format(*m.groups())
    return None


def _extract_auth_url(line: str) -> str | None:
    """Return an authorization URL from *line* if it looks like an auth prompt."""
    if not _AUTH_HINT_RE.search(line) or _AUTH_NOISE_RE.search(line):
        return None
    m = _URL_RE.search(line)
    return m.group(0) if m else None


def _valid_port(value: int | None) -> int | None:
    return value if value is not None and 1 <= value <= 65535 else None


def _extract_callback_port(line: str) -> int | None:
    """Return the loopback callback port mcp-remote announced on *line*."""
    m = _CALLBACK_PORT_RE.search(line)
    if m:
        return _valid_port(int(m.group(1)))
    # Fall back to the port of any loopback URL on the line, e.g.
    # "OAuth callback server listening at http://127.0.0.1:8887".
    m = _URL_RE.search(line)
    if not m or not _is_loopback_url(m.group(0)):
        return None
    try:
        return _valid_port(urlparse(m.group(0)).port)
    except ValueError:
        return None


def _is_loopback_url(url: str) -> bool:
    """Return whether *url* points at a local callback listener."""
    try:
        return (urlparse(url).hostname or "").lower() in {
            "127.0.0.1", "localhost", "::1",
        }
    except ValueError:
        return False


def _auth_timeout_from_command(parts: list[str]) -> float | None:
    """Return mcp-remote's ``--auth-timeout`` (seconds) if the command sets one."""
    for i, token in enumerate(parts):
        if token == "--auth-timeout" and i + 1 < len(parts):
            raw = parts[i + 1]
        elif token.startswith("--auth-timeout="):
            raw = token.split("=", 1)[1]
        else:
            continue
        try:
            seconds = float(raw)
        except ValueError:
            return None
        # An absurd value is a typo, not an instruction to wait a week.
        return seconds if 0 < seconds <= 86400 else None
    return None


# Process-group ids of bridges this process started and has not yet reaped.
# ``npx -y mcp-remote`` runs as npx -> sh -> node, and killing only the npx PID
# orphaned the node grandchild, which kept its loopback OAuth callback port
# bound: every later authorization attempt then died with EADDRINUSE.  Each
# bridge therefore gets its own process group, and the whole group is killed.
_live_groups: set[int] = set()
_live_groups_lock = threading.Lock()


def _group_still_known(pgid: int) -> bool:
    """Whether ``pgid`` is one this proxy started and has not reaped yet.

    A group id is not reused while any of its members lives, so while the
    proxy's own record holds the id the group is still this bridge's — even if
    the leader has already exited and been reaped.  ``_forget_group`` drops the
    record when the last member is gone (close(), or a later kill), which is
    what stops a recycled id from being signalled.
    """
    with _live_groups_lock:
        return pgid in _live_groups


def _kill_process_tree(proc: "asyncio.subprocess.Process | None", sig: int = signal.SIGKILL) -> None:
    """Send *sig* to *proc* and every process it spawned (best-effort).

    ``npx`` and ``uvx`` routinely exit before the server they launched, leaving
    that grandchild running; signalling only the direct child orphaned it (it
    kept mcp-remote's loopback callback port bound).  The whole group goes, and
    for an already-reaped leader the group is still signalled while the proxy's
    own record says it is ours.
    """
    if proc is None:
        return
    if hasattr(os, "killpg") and _group_still_known(proc.pid):
        try:
            # start_new_session=True makes the child a group leader: pgid == pid.
            os.killpg(proc.pid, sig)
            return
        except (ProcessLookupError, PermissionError):
            pass
    if proc.returncode is None:
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass


def _forget_group(proc: "asyncio.subprocess.Process | None") -> None:
    if proc is not None:
        with _live_groups_lock:
            _live_groups.discard(proc.pid)


@atexit.register
def _kill_live_groups() -> None:
    # A new session also detaches bridges from the terminal, so Ctrl+C on the
    # proxy no longer reaches them; without this they would outlive it.
    with _live_groups_lock:
        groups = list(_live_groups)
        _live_groups.clear()
    for pgid in groups:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, AttributeError):
            pass


class ProcessSession:
    """A long-lived connection to a single stdio MCP server process."""

    def __init__(
        self,
        command: str,
        cwd: str | None = None,
        env_keys: list[str] | None = None,
    ) -> None:
        self.command = command
        self.cwd = cwd
        self.env_keys = list(env_keys or [])
        self._parts: list[str] = shlex.split(command)
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_id = 0
        # stderr is consumed by a background reader (see _consume_stderr) so we
        # can scrape OAuth authorization URLs in real time; the reader keeps a
        # bounded tail buffer that _drain_stderr_tail reports on failure.
        self._stderr_tail: list[str] = []
        self._stderr_task: asyncio.Task | None = None
        # Authorization URL most recently printed by the subprocess, if any.
        self.pending_auth_url: str | None = None
        # Replies are matched to requests by JSON-RPC id, so a notification or a
        # late reply cannot be mistaken for the answer to the current call.
        self._pending: dict[int, asyncio.Future] = {}
        self._stdout_task: asyncio.Task | None = None
        self._stdout_noise: list[str] = []
        # Set when the server sends notifications/tools/list_changed (servers
        # such as colab-mcp add tools at run time).  server.py re-lists the
        # tools after the next call and clears it.
        self.tools_changed = False
        # Counts spawns, so server.py can tell that the process it last listed
        # tools from has been replaced by a fresh one.
        self.generation = 0
        # mcp-remote holds the handshake open for its own --auth-timeout.
        # Abandoning initialize before then kills the OAuth callback listener
        # out from under a user who is still authorizing — and out from under
        # the manual-callback paste flow, which replays into that listener.
        declared = _auth_timeout_from_command(self._parts)
        self.init_timeout = (
            max(AUTH_INIT_TIMEOUT, declared + 30) if declared else AUTH_INIT_TIMEOUT
        )

    # ── internal ──────────────────────────────────────────────────────────────

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _send(self, msg: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        data = json.dumps(msg, separators=(",", ":")) + "\n"
        try:
            self._proc.stdin.write(data.encode())
            await self._proc.stdin.drain()
        except (RuntimeError, BrokenPipeError, ConnectionResetError):
            # The subprocess died before we could write.  The transport's own
            # message names an internal uvloop handle and explains nothing, so
            # report the real cause with whatever the process said on the way out.
            stage = (
                "before it could be initialized"
                if self.command not in authenticated_commands
                else "mid-session"
            )
            stderr_tail = await self._drain_stderr_tail()
            suffix = f"\nsubprocess stderr (tail): {stderr_tail}" if stderr_tail else ""
            raise EOFError(f"MCP process exited {stage}{suffix}") from None

    async def _read_stdout(self) -> None:
        """Route every stdout line to whichever request is waiting for its id.

        One MCP message is one line, but a line is not necessarily the reply to
        the request just sent: servers emit notifications (logging, progress,
        cancellation) whenever they like, and a reply that arrives after its
        caller timed out is still queued behind it.  Reading positionally made
        the first of those the "response", and every later call was then
        answered by the previous call's reply — permanently, and silently.
        """
        assert self._proc and self._proc.stdout
        try:
            while True:
                try:
                    line = await self._proc.stdout.readline()
                except ValueError as exc:
                    # readline() raises this when one line exceeds the stream
                    # limit.  asyncio's wording names no remedy.
                    self._fail_pending(
                        RuntimeError(
                            f"MCP server sent a message longer than {STREAM_LIMIT} "
                            f"bytes ({exc}). Raise MCPPROXY_STREAM_LIMIT."
                        )
                    )
                    return
                if not line:
                    break
                text = line.decode(errors="replace").strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except json.JSONDecodeError:
                    # A wrapper script writing a banner to stdout is not fatal —
                    # it used to raise straight out of whichever call was in
                    # flight and leave the session desynchronized.
                    self._note_noise(text)
                    continue
                if not isinstance(message, dict):
                    self._note_noise(text)
                    continue
                rid = message.get("id")
                if rid is None:
                    # A notification: nothing is waiting on it.
                    if message.get("method") == "notifications/tools/list_changed":
                        self.tools_changed = True
                    continue
                waiter = self._pending.pop(rid, None)
                if waiter is None:
                    # A reply whose caller already gave up.  Dropping it here is
                    # the point: it must not become the next caller's answer.
                    continue
                if not waiter.done():
                    waiter.set_result(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — the reader must not die silently
            self._fail_pending(exc)
            return
        # stdout closed: the process is gone.
        stderr_tail = await self._drain_stderr_tail()
        suffix = f"\nsubprocess stderr (tail): {stderr_tail}" if stderr_tail else ""
        self._fail_pending(EOFError(f"MCP process closed stdout{suffix}"))

    def _note_noise(self, text: str) -> None:
        """Record a non-JSON stdout line for diagnostics, bounded."""
        self._stdout_noise.append(text[:500])
        if len(self._stdout_noise) > 10:
            del self._stdout_noise[:-10]

    def _fail_pending(self, exc: BaseException) -> None:
        for waiter in list(self._pending.values()):
            if not waiter.done():
                waiter.set_exception(exc)
        self._pending.clear()

    def _start_stdout_reader(self) -> None:
        # A session that was replaced must not leave its old reader draining the
        # new process's stream.  Cancelled here, not merely overwritten: the old
        # coroutine would otherwise keep reading and steal replies.
        if self._stdout_task is not None and not self._stdout_task.done():
            self._stdout_task.cancel()
        self._stdout_task = asyncio.ensure_future(self._read_stdout())

    async def _request(self, method: str, params: Any, timeout: float) -> dict[str, Any]:
        """Send a request and wait for the reply carrying its own id."""
        rid = self._new_id()
        waiter: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = waiter
        try:
            await self._send(
                {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
            )
            return await asyncio.wait_for(waiter, timeout=timeout)
        finally:
            # Whether we timed out or failed to send, stop waiting for this id so
            # a late reply is discarded by the reader rather than mismatched.
            self._pending.pop(rid, None)

    async def _consume_stderr(self) -> None:
        """Continuously read subprocess stderr.

        Keeps a bounded tail (for crash diagnostics) and scrapes any OAuth
        authorization URL so the UI can surface a clickable "Authorize" link
        while the spawn is blocked on the user completing the browser flow.
        """
        assert self._proc and self._proc.stderr
        try:
            while True:
                raw = await self._proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode(errors="replace").rstrip("\n")
                self._stderr_tail.append(line)
                if len(self._stderr_tail) > 50:
                    del self._stderr_tail[:-50]
                port = _extract_callback_port(line)
                if port is not None:
                    callback_listener_ports[self.command] = port
                url = _extract_auth_url(line)
                if url:
                    # mcp-remote prints both the provider authorization URL and
                    # its localhost callback-listener URL. Never let the latter
                    # replace the external URL the user actually needs to open.
                    if (
                        self.pending_auth_url
                        and not _is_loopback_url(self.pending_auth_url)
                        and _is_loopback_url(url)
                    ):
                        continue
                    self.pending_auth_url = url
                    pending_auth_urls[self.command] = url
                    print(
                        f"[mcpproxy] authorization required for "
                        f"'{self.command}' — authorization URL captured",
                        flush=True,
                    )
        except Exception:
            traceback.print_exc()

    def _start_stderr_reader(self) -> None:
        if self._stderr_task is None or self._stderr_task.done():
            self._stderr_task = asyncio.ensure_future(self._consume_stderr())

    def _clear_pending_auth(self) -> None:
        self.pending_auth_url = None
        pending_auth_urls.pop(self.command, None)

    async def _drain_stderr_tail(self, max_bytes: int = 4096) -> str:
        """Return the buffered tail of subprocess stderr (best-effort)."""
        # Give the background reader a moment to flush any final lines.
        await asyncio.sleep(0.1)
        text = "\n".join(self._stderr_tail).strip()
        return text[-max_bytes:]

    async def _start(self) -> None:
        try:
            await self._start_inner()
        except Exception as exc:
            # Nothing else records why a bridge died: setup "succeeds" because
            # handlers are only closures, so without this the provider reports
            # ready and the cause reaches the server's stdout and nowhere else.
            authenticated_commands.discard(self.command)
            bridge_errors[self.command] = (
                _classify_failure(self._stderr_tail, self.command)
                or (self._stderr_tail[-1] if self._stderr_tail else str(exc))
            )
            # A process that outlived a failed handshake is not usable: _alive()
            # would be true, so the next tool call would skip _start entirely and
            # write to a subprocess that never completed initialize.
            if self._proc is not None:
                _kill_process_tree(self._proc)
                _forget_group(self._proc)
            raise

    async def _start_inner(self) -> None:
        # Deliberately does *not* pre-emptively clear authenticated_commands:
        # the periodic refresh spawns a throwaway session under the same command
        # key as a live, healthy one, and blanking the status up front made the
        # UI report "unknown" for the duration of every renewal.  A spawn that
        # fails clears it in _start's handler instead.
        bridge_errors.pop(self.command, None)
        env = self._build_env()
        complaint = check_header_credentials(self.command, env)
        if complaint is not None:
            # Caught before the spawn: mcp-remote would send the broken header,
            # get a 401, and report it as an unrelated OAuth failure.
            bridge_errors[self.command] = complaint
            raise RuntimeError(complaint)
        self._proc = await asyncio.create_subprocess_exec(
            *self._parts,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.cwd,
            env=env,
            limit=STREAM_LIMIT,
            start_new_session=True,
        )
        self.generation += 1
        with _live_groups_lock:
            _live_groups.add(self._proc.pid)
        # Begin scraping stderr immediately so an OAuth authorization URL is
        # captured even though the initialize response below blocks until the
        # user finishes authorizing.
        if self._stderr_task is not None and not self._stderr_task.done():
            self._stderr_task.cancel()
        self._stderr_tail.clear()
        self._pending.clear()
        self._start_stderr_reader()
        self._start_stdout_reader()
        # A generous timeout: an OAuth bridge (mcp-remote) holds the handshake
        # open until the interactive browser authorization completes.  With a
        # valid cached token this returns immediately.  self.init_timeout
        # honours the command's own --auth-timeout so we never give up first.
        await self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mcpproxy", "version": "1.0"},
            },
            timeout=self.init_timeout,
        )
        # Handshake completed → any pending authorization is resolved.
        self._clear_pending_auth()
        bridge_errors.pop(self.command, None)
        authenticated_commands.add(self.command)
        # notifications/initialized (no response expected)
        await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _build_env(self) -> dict[str, str]:
        """Return the env dict for the subprocess.

        Starts from a copy of this process' environment and takes out every
        variable that is a secret of the proxy or of another provider.  A
        command gets what it declares (``env_keys``) plus whatever it had when
        the proxy started, minus the credentials: a plain ``os.environ.copy()``
        handed all of them to each spawned server, and a hard allow-list of a
        few names broke servers that need their cache, timezone, proxy or
        certificate settings.  Only names are ever printed, never values.

        The env *file* wins for a declared key, so a secret added through the
        Secrets UI reaches the next spawn; the process environment is the
        fallback for a key that came from the shell instead.
        """
        env = dict(os.environ)
        env_file = os.environ.get("MCP_ENV_FILE", ".env")
        try:
            file_values = read_env_file(env_file)
            file_keys = set(file_values)
        except Exception as exc:
            # Name the path only: a traceback from the parse would carry a
            # line of the file, and that line is a secret.
            print(
                f"[mcpproxy] could not read env file {env_file}: "
                f"{type(exc).__name__}",
                flush=True,
            )
            file_values, file_keys = {}, set()

        # What this provider asked for, with the file's current value first: a
        # secret added through the Secrets UI reaches the next spawn, which the
        # process environment alone would never show.  A declared key absent
        # from both sources is dropped so it cannot arrive as an empty value.
        for key in self.env_keys:
            if key in file_values:
                env[key] = file_values[key]
            elif key in os.environ:
                env[key] = os.environ[key]
            else:
                env.pop(key, None)

        removed = sorted(_secret_names_for_spawn(file_keys))
        for key in removed:
            if key in self.env_keys:
                continue  # declared by this provider: it is theirs to use
            env.pop(key, None)
        if removed:
            print(
                f"[mcpproxy] {self.command}: withheld from the server: "
                f"{', '.join(removed)}. Declare one under the provider's "
                "package.env_keys / repository.env_keys to pass it.",
                flush=True,
            )
        return env

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    # ── public ────────────────────────────────────────────────────────────────

    async def list_tools(self) -> list[dict[str, Any]]:
        async with self._lock:
            if not self._alive():
                await self._start()
            resp = await self._request("tools/list", {}, timeout=30.0)
        return resp.get("result", {}).get("tools", [])

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        async with self._lock:
            if not self._alive():
                await self._start()
            resp = await self._request(
                "tools/call",
                {"name": tool_name, "arguments": arguments},
                timeout=120.0,
            )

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
        self._clear_pending_auth()
        self._fail_pending(EOFError("MCP session closed"))
        for task in (self._stderr_task, self._stdout_task):
            if task is not None:
                task.cancel()
        self._stderr_task = None
        self._stdout_task = None
        if self._proc:
            try:
                self._proc.stdin.close()  # type: ignore[union-attr]
                await asyncio.wait_for(self._proc.wait(), timeout=5)
                # The direct child exiting says nothing about its children:
                # clear out anything left in the group (a lingering node
                # process still holding the OAuth callback port).
                _kill_process_tree(self._proc, signal.SIGTERM)
            except Exception:
                _kill_process_tree(self._proc)
            _forget_group(self._proc)
            self._proc = None

    def kill(self) -> None:
        """Kill the subprocess tree without awaiting it.

<longcat_arg_value>        Signals work from any thread or event loop, unlike ``close()``, which
        must run on the loop that spawned the process.  The owning loop's
        stdout reader then sees EOF and fails whatever was waiting, and the
        next call finds ``_alive()`` false and respawns.

        A leader that already exited is still killed by group: npx and uvx
        leave the server running, and its group id stays this bridge's until
        every member is gone.
        """
        if self._proc is not None and (self._alive() or _group_still_known(self._proc.pid)):
            _kill_process_tree(self._proc)
        _forget_group(self._proc)


# Backward-compatible alias
NpxSession = ProcessSession


# ---------------------------------------------------------------------------
# Module-level session registry  (one session per (command, cwd) pair)
# ---------------------------------------------------------------------------

_sessions: dict[tuple[str, str | None, tuple[str, ...]], ProcessSession] = {}


def get_session(
    command: str,
    cwd: str | None = None,
    env_keys: list[str] | None = None,
) -> ProcessSession:
    """Return (creating if needed) the persistent session for *command*.

    Sessions are keyed on (command, cwd, env_keys) so that two providers
    that share a spawn command but live in different workdirs or use
    different env-key sets get distinct subprocesses.
    """
    key = (command, cwd, tuple(env_keys or ()))
    if key not in _sessions:
        _sessions[key] = ProcessSession(command, cwd=cwd, env_keys=env_keys)
    return _sessions[key]


def kill_sessions_for(command: str) -> int:
    """Kill every live persistent session spawned from *command*.

    Returns how many were killed.  Used before re-authorizing: a live bridge
    may still hold the loopback callback port the new one needs to bind.
    """
    killed = 0
    for (cmd, _cwd, _keys), session in list(_sessions.items()):
        if cmd != command:
            continue
        proc = session._proc
        # A leader that already exited still owns its group (npx/uvx leave the
        # server running), so a dead session's group must go too.
        if session._alive() or (proc is not None and _group_still_known(proc.pid)):
            session.kill()
            killed += 1
    return killed


class ConcurrentSpawnError(RuntimeError):
    """A throwaway spawn was refused because one is already in flight.

    An ordinary, expected condition — the startup warm-up holds a spawn open for
    the whole authorization window, so anything that introspects the same bridge
    meanwhile lands here.  Callers should report it as a state ("waiting for
    authorization"), not as a failure, and can use ``command`` to look up the
    pending authorization URL.
    """

    def __init__(self, command: str, message: str) -> None:
        super().__init__(message)
        self.command = command


def is_spawning(command: str) -> bool:
    """Whether a throwaway spawn of *command* is currently in flight."""
    with _spawn_lock:
        return command in _spawning


async def introspect(
    command: str,
    cwd: str | None = None,
    env_keys: list[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Spawn a *fresh* process, fetch its tools/list, then shut it down.
    Used by the frontend wizard — does not affect the persistent session registry.

    Refuses to run while another throwaway spawn of the same command is in
    flight.  Two mcp-remote processes for one remote server share the PKCE
    verifier cached under MCP_REMOTE_CONFIG_DIR and overwrite each other, so
    the callback for the first flow then dies with "code_verifier does not
    match the stored code challenge".  Startup warm-up, the wizard and the
    re-authorize button can all reach this at once.

    Persistent tool-call sessions (``get_session``) are deliberately *not*
    guarded: they are already one per command, and blocking a real tool call
    behind a warm-up parked on an OAuth prompt would be worse than the race.
    """
    with _spawn_lock:
        if command in _spawning:
            # Deliberately does not repeat the command: it carries credential
            # file paths and is unreadable in a log line, and the caller already
            # knows which provider it asked about.
            raise ConcurrentSpawnError(
                command,
                "This bridge is already starting and may be waiting for "
                "authorization. Complete or cancel that attempt rather than "
                "starting a second one — two bridges would overwrite each "
                "other's stored PKCE verifier.",
            )
        _spawning.add(command)
    session: ProcessSession | None = None
    try:
        # Constructed inside the try: shlex.split raises on an unbalanced quote,
        # and leaving that outside stranded the command in _spawning forever —
        # every later introspect then reported a bridge that was "already
        # starting" until the process restarted.
        session = ProcessSession(command, cwd=cwd, env_keys=env_keys)
        await session._start()
        return await session.list_tools()
    except Exception as exc:
        traceback.print_exc()
        raise RuntimeError(f"Failed to introspect '{command}': {exc}") from exc
    finally:
        # Release the guard first: a failure inside close() must not strand it.
        with _spawn_lock:
            _spawning.discard(command)
        if session is not None:
            await session.close()
