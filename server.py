"""
Config-driven MCP server.

Each YAML file in MCP_TOOL_CONFIG_DIR defines one *provider*.  Two kinds:

  Code provider    — has a ``code:`` block with async Python functions.
  Package provider — has a ``package:`` block; tool calls are proxied to
                     the subprocess over stdio (no code block needed).
                     Supports any command: npx, uvx, python -m, or an
                     installed binary.
                     Legacy ``npx:`` key is also accepted (backward compat).

Provider YAML keys:
  code:            Python source executed once at startup (code providers).
  package:
    command:       Full command to spawn the MCP server, e.g.:
                     "npx @playwright/mcp@latest --isolated"
                     "uvx mcp-server-fetch"
                     "python -m mcp_server_github"
                     "mcp-server-github"
  requirements:    List of pip packages installed before the server starts.
  setup_commands:  List of shell commands run on every server startup
                   (e.g. "npx playwright install chrome").
  tools:           List of tool declarations:
    name           — unique MCP tool name (advertised as
                     "<provider>__<name>", with the provider's filename
                     normalized to [a-zA-Z0-9-])
    function       — async function name from code block (code providers only)
    description    — shown to the LLM
    enabled        — optional bool, default true; when false the tool is
                     not registered (kept in YAML so you can re-enable
                     it without re-typing the schema)
    input_schema   — JSON Schema object
    secrets.env    — maps handler arg names to environment variable names
    secrets.headers — maps handler arg names to MCP HTTP request header
                     names; a non-empty caller header takes precedence over
                     secrets.env, which becomes the fallback (one retry
                     after an explicit 401/403 from the caller credential)
    auth           — arbitrary dict forwarded to context["auth"]
    retry_on_401   — optional bool overriding the provider's managed-auth
                     auth.retry_on_401 for this tool
    auth_resources — optional list (device_code auth): which resources'
                     tokens this tool receives
    auth_inject    — optional bool; false runs the tool without resolving or
                     injecting the managed credential (sign-in tools)
  auth:            Optional managed sign-in for code providers (see
                   code_auth.py): the credential is resolved by mcpproxy and
                   injected as the hidden argument named by auth.inject_as.

No changes to this file are needed when adding new tools or providers.
The HTTP frontend (UI) runs on port 8889 alongside the MCP server on 8888.
"""

import asyncio
import builtins
import inspect
import os
import re
import shlex
import subprocess
import sys
import threading
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import uvicorn
import yaml
from fastmcp import Context, FastMCP

import process_runner
from config import (
    CONFIG_DIR,
    MCP_HOST,
    MCP_PORT,
    REPOS_DIR,
    SERVER_NAME,
    UI_HOST,
    UI_PORT,
    refresh_env,
)

mcp = FastMCP(SERVER_NAME)

SECRET_KEYS = {"password", "token", "secret", "api_key", "apikey", "authorization"}

_JSON_TYPE_MAP: dict[str, type] = {
    "string": str,
    "integer": int,
    "boolean": bool,
    "number": float,
    "object": dict,
    "array": list,
}

SUBPROCESS_KEYS = ("package",)

ADVERTISED_NAME_SEP = "__"

# Maximum wall-clock time (seconds) a single build command may run before
# materialize_repository gives up.  Protects against users pasting a
# long-running server start (e.g. `npm run start:dev`) into build_commands.
BUILD_COMMAND_TIMEOUT = int(os.environ.get("MCPPROXY_BUILD_TIMEOUT", "600"))

# When enabled (default), provider setup (pip / build / setup_commands) runs on a
# background thread so the MCP server starts accepting requests immediately.
# Tools whose provider is still installing return a "still initializing, retry
# shortly" directive instead of failing.  Set MCPPROXY_BACKGROUND_SETUP=0 to fall
# back to the old behaviour (setup runs synchronously before the server starts).
def _background_setup_enabled() -> bool:
    return os.environ.get("MCPPROXY_BACKGROUND_SETUP", "1").strip().lower() not in (
        "0", "false", "no", "off", ""
    )


# The built-in file tools are read-only except mcpproxy__deletefile, which removes
# a file (or an already-empty directory) for good.  It is registered by default;
# set MCPPROXY_ENABLE_DELETEFILE=0 to keep the built-in file surface read-only.
# Built-ins bypass the per-tool `enabled: false` switch that YAML providers have,
# so this env var is the only way to withhold the tool.
def _delete_file_enabled() -> bool:
    return os.environ.get("MCPPROXY_ENABLE_DELETEFILE", "1").strip().lower() not in (
        "0", "false", "no", "off", ""
    )


# Seconds advertised in the retry directive returned for a not-yet-ready tool.
INIT_RETRY_SECONDS = int(os.environ.get("MCPPROXY_INIT_RETRY_SECONDS", "15"))


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def normalize_provider_name(name: str) -> str:
    """Normalize a provider name for use as a tool-name prefix.

    Any character outside [a-zA-Z0-9] is replaced with a single ``-`` so the
    result is a stable, MCP-safe identifier (callers can prepend it to a
    tool name with ``__`` to namespace it: ``playwright__browser_navigate``).
    """
    return re.sub(r"[^a-zA-Z0-9]", "-", name or "")


def advertised_tool_name(provider_name: str, tool_name: str) -> str:
    """Return the namespaced tool name advertised to MCP clients."""
    return f"{normalize_provider_name(provider_name)}{ADVERTISED_NAME_SEP}{tool_name}"


def tool_is_enabled(tool_spec: dict[str, Any]) -> bool:
    """Return False only when the spec explicitly sets ``enabled: false``."""
    return tool_spec.get("enabled", True) is not False


def redact_secrets(value: Any) -> Any:
    try:
        if isinstance(value, dict):
            redacted: dict[Any, Any] = {}
            for key, item in value.items():
                key_text = str(key).lower()
                if any(s in key_text for s in SECRET_KEYS):
                    redacted[key] = "[REDACTED]"
                else:
                    redacted[key] = redact_secrets(item)
            return redacted
        if isinstance(value, list):
            return [redact_secrets(item) for item in value]
        return value
    except Exception as exc:
        print(f"redact_secrets error: {exc}")
        traceback.print_exc()
        return "[REDACTION_ERROR]"


def load_provider_specs(
    config_dir: Path, errors: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """Load all YAML files from config_dir; each is one provider spec.

    One unreadable file must not take the whole server down: the import-time
    loops and ``reload_providers`` both call this, and an exception here would
    stop every other provider (and the built-in tools) from loading.  A bad file
    is reported by path and skipped.

    With *errors* given, each skipped file's reason goes into it under the
    provider name (the filename stem), so a caller that can act on the omission
    knows which file is at fault instead of just seeing one fewer provider.
    """
    specs: list[dict[str, Any]] = []
    for path in sorted(config_dir.glob("*.yaml")):
        try:
            with path.open("r", encoding="utf-8") as f:
                spec = yaml.safe_load(f) or {}
        except Exception as exc:  # noqa: BLE001 — one bad file is not fatal
            print(f"load_provider_specs: skipping {path}: {type(exc).__name__}: {exc}")
            if errors is not None:
                errors[path.stem] = f"unreadable: {type(exc).__name__}"
            continue
        if not isinstance(spec, dict):
            print(f"load_provider_specs: skipping {path}: not a mapping")
            if errors is not None:
                errors[path.stem] = "not a mapping"
            continue
        spec["_config_path"] = str(path)
        specs.append(spec)
    return specs


def exec_provider_code(spec: dict[str, Any]) -> dict[str, Any]:
    """Execute the provider's ``code`` block; return the resulting namespace."""
    code = spec.get("code", "")
    if not code:
        return {}
    source_path = spec.get("_config_path", "<yaml>")
    namespace: dict[str, Any] = {"__builtins__": builtins}
    try:
        exec(compile(code, source_path, "exec"), namespace)
    except Exception as exc:
        print(f"exec_provider_code error in {source_path}: {exc}")
        traceback.print_exc()
        raise
    return namespace


@dataclass(frozen=True)
class SecretSource:
    """Where a hidden secret argument's value comes from: a name, never a value."""

    kind: str  # "header" or "env"
    name: str

    def describe(self) -> str:
        if self.kind == "header":
            return f"request header {self.name}"
        return f"environment variable {self.name}"


@dataclass
class SecretPlan:
    """Handler kwargs for the primary attempt and the optional auth fallback.

    ``fallback_kwargs`` is ``None`` unless a caller-header credential was used
    and every header-sourced argument has a configured fallback value, in
    which case it holds the same kwargs with those arguments replaced.
    ``sources`` is diagnostic metadata naming each argument's sources; it
    never contains values.  The value-bearing fields are excluded from
    ``repr`` so an accidental print of the plan cannot disclose a secret.
    """

    primary_kwargs: dict[str, Any] = field(repr=False)
    fallback_kwargs: dict[str, Any] | None = field(repr=False, default=None)
    sources: dict[str, dict[str, SecretSource | None]] = field(default_factory=dict)
    secret_values: tuple[str, ...] = field(repr=False, default=())


def extract_request_headers(ctx: Context | None) -> dict[str, str]:
    """Return the current MCP HTTP request's headers with lower-cased names.

    The request is read from the per-call FastMCP ``Context`` (its
    ``request_context.request`` is the Starlette request for HTTP
    transports), falling back to FastMCP's ``get_http_headers()``, which is
    backed by a request-scoped ContextVar.  No module-global state is used,
    so concurrent calls from different MCP clients never see each other's
    headers.  Any failure (stdio transport, no active request, the REST
    ``/v1/tools`` path passing ``ctx=None``) yields ``{}`` so header-sourced
    secrets are treated as absent and the configured fallback applies.

    Error reporting below names only the exception type: header values are
    credentials, and an exception raised while reading them could embed one.
    """
    if ctx is None:
        return {}
    request = None
    try:
        request = getattr(ctx.request_context, "request", None)
    except Exception as exc:  # older FastMCP raises outside a live request
        print(f"[server:extract_request_headers] request context unavailable: {type(exc).__name__}")
    headers = getattr(request, "headers", None) if request is not None else None
    try:
        if headers is None:
            from fastmcp.server.dependencies import get_http_headers

            headers = get_http_headers(include_all=True)
        return {str(name).lower(): str(value) for name, value in headers.items()}
    except Exception as exc:
        print(f"[server:extract_request_headers] could not read request headers: {type(exc).__name__}")
        return {}


def _missing_secret_message(header_name: str | None, env_name: str | None) -> str:
    """Name the configured sources of a missing secret, never any value."""
    if header_name and env_name:
        return (
            f"Missing required secret: request header {header_name} was not provided "
            f"and environment variable {env_name} is not set"
        )
    if header_name:
        return f"Missing required secret request header: {header_name}"
    return f"Missing required secret environment variable: {env_name}"


def plan_secret_injection(
    tool_spec: dict[str, Any],
    kwargs: dict[str, Any],
    request_headers: dict[str, str] | None = None,
) -> SecretPlan:
    """Omit absent optionals and resolve every hidden secret argument.

    For each argument in ``secrets.headers`` / ``secrets.env``: a non-empty
    (after stripping whitespace) caller header wins; otherwise the configured
    environment variable is used; with neither, a ``RuntimeError`` naming the
    configured sources is raised.  Header names match case-insensitively.
    """
    # FastMCP invokes generated tool functions with ``None`` for omitted
    # optional parameters.  Forwarding those nulls changes MCP semantics:
    # upstream servers commonly validate an optional string as a string
    # when present, so ``{"offset": null}`` fails where omission succeeds.
    # Preserve meaningful falsey values while dropping only ``None``.
    resolved = {key: value for key, value in kwargs.items() if value is not None}
    secrets_cfg = tool_spec.get("secrets") or {}
    env_map = secrets_cfg.get("env") or {}
    header_map = secrets_cfg.get("headers") or {}
    if not isinstance(header_map, dict):
        raise RuntimeError("secrets.headers must map handler argument names to header names")
    if env_map:
        # Pick up a credential rotated through the Secrets UI without
        # waiting for a restart; a no-op stat() when nothing has changed.
        refresh_env()

    headers = {str(name).lower(): value for name, value in (request_headers or {}).items()}
    primary = dict(resolved)
    fallback = dict(resolved)
    used_header = False
    fallback_complete = True
    sources: dict[str, dict[str, SecretSource | None]] = {}
    values: list[str] = []

    for arg_name in list(header_map) + [a for a in env_map if a not in header_map]:
        header_name = header_map.get(arg_name)
        env_name = env_map.get(arg_name)
        header_value = None
        if header_name:
            raw = headers.get(str(header_name).lower())
            if raw is not None and str(raw).strip():
                header_value = str(raw).strip()
        env_value = (os.environ.get(env_name) or None) if env_name else None

        if header_value is not None:
            used_header = True
            primary[arg_name] = header_value
            values.append(header_value)
            env_source = SecretSource("env", env_name) if env_value else None
            sources[arg_name] = {"primary": SecretSource("header", header_name), "fallback": env_source}
            if env_value:
                fallback[arg_name] = env_value
                values.append(env_value)
            else:
                fallback_complete = False
        elif env_value:
            primary[arg_name] = env_value
            fallback[arg_name] = env_value
            values.append(env_value)
            sources[arg_name] = {"primary": SecretSource("env", env_name), "fallback": None}
        else:
            raise RuntimeError(_missing_secret_message(header_name, env_name))

    return SecretPlan(
        primary_kwargs=primary,
        fallback_kwargs=fallback if used_header and fallback_complete else None,
        sources=sources,
        secret_values=tuple(values),
    )


def resolve_secret_defaults(
    tool_spec: dict[str, Any],
    kwargs: dict[str, Any],
    request_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Omit absent optionals and inject secrets from caller headers or the environment.

    Returns the kwargs for the primary attempt; see ``plan_secret_injection``.
    """
    try:
        return plan_secret_injection(tool_spec, kwargs, request_headers).primary_kwargs
    except Exception as exc:
        print(f"resolve_secret_defaults error: {exc}")
        traceback.print_exc()
        raise


def resolve_env_defaults(tool_spec: dict[str, Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Backward-compatible alias: environment-only secret resolution."""
    return resolve_secret_defaults(tool_spec, kwargs)


# Only 401 means "this credential was not accepted".  A 403 is a decision by
# the upstream about the *caller's* grant (scope, rate limit, WAF, resource
# permission); retrying it with the server's own env credential would run the
# call under a broader identity than the caller presented, and would repeat a
# possibly mutating request that already failed.
_RETRYABLE_AUTH_STATUSES = frozenset({401})
_AUTH_FAILURE_STATUSES = frozenset({401, 403})


def _explicit_status(value: Any) -> int | None:
    """Return ``value`` if it is an integer HTTP status (bools excluded)."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _auth_failure_status(outcome: Any) -> int | None:
    """Return 401/403 when ``outcome`` explicitly reports one, else ``None``.

    Recognises the conventions mcpproxy handlers use: an exception carrying
    ``status_code`` / ``status`` / ``http_status`` or a ``response`` with a
    ``status_code`` (``httpx.HTTPStatusError``), and a dict result with a
    numeric ``status`` / ``status_code`` that is not marked ``ok: True``
    (``rest_provider`` returns ``{"ok": False, "status": 401, ...}``).
    Error text such as "unauthorized" is deliberately not inspected, and
    ``ok: False`` alone is never an authentication failure.
    """
    candidates: list[Any] = []
    if isinstance(outcome, BaseException):
        for attr in ("status_code", "status", "http_status"):
            candidates.append(getattr(outcome, attr, None))
        response = getattr(outcome, "response", None)
        if response is not None:
            candidates.append(getattr(response, "status_code", None))
    elif isinstance(outcome, dict):
        if outcome.get("ok") is True:
            return None
        candidates.extend([outcome.get("status"), outcome.get("status_code")])
    for candidate in candidates:
        status = _explicit_status(candidate)
        if status in _AUTH_FAILURE_STATUSES:
            return status
    return None


def _is_auth_failure(outcome: Any) -> bool:
    """True only for an explicit HTTP 401/403 exception or structured result.

    The status is not looked at in the 2xx body unless it explicitly reports
    one: an upstream that answers 200 with ``{"status": 401}`` is describing its
    own payload, not refusing this request.
    """
    return _auth_failure_status(outcome) is not None


def _retryable_auth_status(outcome: Any) -> int | None:
    """Return 401 when the outcome is an authentication failure worth retrying.

    A caller-header credential that drew a 401 was rejected; the configured env
    credential may be accepted instead.  403 is deliberately absent.
    """
    status = _auth_failure_status(outcome)
    return status if status in _RETRYABLE_AUTH_STATUSES else None


async def invoke_with_secret_fallback(
    handler: Callable[..., Any],
    runtime_context: dict[str, Any],
    plan: SecretPlan,
    tool_label: str,
) -> Any:
    """Call ``handler`` with the primary kwargs, retrying at most once.

    The single retry happens only when the plan carries fallback kwargs (a
    caller-header credential was used and a configured fallback exists) and the
    first attempt explicitly failed with HTTP 401, i.e. was rejected before
    authorization, so the configured env credential is a plausible substitute.
    403 never retries: the upstream answered a decision about the caller's grant,
    and re-running under another credential both exceeds that grant and risks a
    second execution of a mutating call.  Any other failure, and anything the
    retry itself produces, is returned or raised unchanged.
    """
    try:
        result = await handler(context=runtime_context, **plan.primary_kwargs)
    except Exception as exc:
        status = _retryable_auth_status(exc)
        if plan.fallback_kwargs is None or status is None:
            raise
        _log_secret_fallback(tool_label, status, plan)
        return await handler(context=runtime_context, **plan.fallback_kwargs)
    if plan.fallback_kwargs is not None:
        status = _retryable_auth_status(result)
        if status is not None:
            _log_secret_fallback(tool_label, status, plan)
            return await handler(context=runtime_context, **plan.fallback_kwargs)
    return result


def _log_secret_fallback(tool_label: str, status: int, plan: SecretPlan) -> None:
    """Log the one-time fallback by source names only."""
    swaps = ", ".join(
        f"{arg}: {src['primary'].describe()} -> {src['fallback'].describe()}"
        for arg, src in plan.sources.items()
        if src["primary"] and src["primary"].kind == "header" and src["fallback"]
    )
    print(
        f"[server:invoke_with_secret_fallback] {tool_label}: caller credential rejected "
        f"(HTTP {status}); retrying once with configured fallback ({swaps})"
    )


def _scrub_secret_values(text: str, values: tuple[str, ...]) -> str:
    """Replace any injected secret value appearing in ``text`` with a marker.

    Values shorter than four characters are skipped: replacing them would
    mangle ordinary text and they are not meaningful credentials.
    """
    for value in sorted(set(values), key=len, reverse=True):
        if len(value) >= 4:
            text = text.replace(value, "[REDACTED]")
    return text


def build_runtime_context(tool_spec: dict[str, Any], ctx: Context | None) -> dict[str, Any]:
    """Assemble the context dict passed as the first argument to every tool function."""
    try:
        return {
            "tool_name": tool_spec["name"],
            "tool_description": tool_spec.get("description", ""),
            "auth": tool_spec.get("auth", {}),
            "mcp_context": ctx,
        }
    except Exception as exc:
        print(f"build_runtime_context error: {exc}")
        traceback.print_exc()
        raise


def _build_typed_signature(
    tool_spec: dict[str, Any],
) -> tuple[inspect.Signature, dict[str, Any]]:
    """Return (Signature, annotations_dict) derived from the tool's input_schema."""
    input_schema = tool_spec.get("input_schema", {})
    properties: dict[str, Any] = input_schema.get("properties", {})
    required_fields: set[str] = set(input_schema.get("required", []))

    params: list[inspect.Parameter] = [
        inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Context)
    ]
    annotations: dict[str, Any] = {"ctx": Context, "return": Any}

    for param_name, param_spec in properties.items():
        if param_name == "ctx":
            # The FastMCP Context is injected as ``ctx``; a schema that also
            # declares it would make inspect.Signature raise "duplicate
            # parameter name" and drop this tool plus every one after it.  The
            # caller's value is dropped rather than silently shadowed.
            print(
                f"_build_typed_signature: ignoring tool property 'ctx', which is "
                "reserved for the request context"
            )
            continue
        json_type = param_spec.get("type", "string")
        if isinstance(json_type, list):
            # A nullable property ("type": ["string", "null"]) is legal JSON
            # Schema and common in upstream MCP inputSchemas; dict.get() would
            # raise TypeError on the unhashable list and abort registration of
            # this tool and every one after it.
            json_type = next((t for t in json_type if t != "null"), "string")
        py_type: type = _JSON_TYPE_MAP.get(json_type, str)

        if param_name in required_fields:
            annotation: Any = py_type
            default = inspect.Parameter.empty
        else:
            annotation = Optional[py_type]  # type: ignore[assignment]
            default = param_spec.get("default", None)

        params.append(
            inspect.Parameter(
                param_name,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=annotation,
                default=default,
            )
        )
        annotations[param_name] = annotation

    return inspect.Signature(params, return_annotation=Any), annotations


def register_tool(
    tool_spec: dict[str, Any],
    handler: Callable[..., Any],
    advertised_name: str | None = None,
) -> None:
    """Register a single MCP tool backed by the given async handler function.

    ``advertised_name`` is the name shown to MCP clients (defaults to
    ``tool_spec["name"]``).  Provider-loaded tools pass a namespaced value
    such as ``playwright__browser_navigate`` so tools from different
    providers cannot collide.  ``tool_spec["name"]`` itself is the
    upstream / unprefixed name used when proxying to subprocesses.
    """
    try:
        exposed_name = advertised_name or tool_spec["name"]

        async def dynamic_tool(ctx: Context, **kwargs: Any) -> Any:
            secret_values: tuple[str, ...] = ()
            try:
                plan = plan_secret_injection(tool_spec, kwargs, extract_request_headers(ctx))
                secret_values = plan.secret_values
                runtime_context = build_runtime_context(tool_spec, ctx)
                return await invoke_with_secret_fallback(handler, runtime_context, plan, exposed_name)
            except Exception as exc:
                # A handler exception can echo an injected credential (e.g. a
                # URL or header in an HTTP error), so scrub both the message
                # returned to the caller and the logged traceback.
                message = _scrub_secret_values(str(exc), secret_values)
                print(f"dynamic_tool error in {exposed_name}: {message}")
                print(_scrub_secret_values(traceback.format_exc(), secret_values), file=sys.stderr, end="")
                return {"ok": False, "error": message, "tool": exposed_name}

        dynamic_tool.__name__ = exposed_name
        sig, annotations = _build_typed_signature(tool_spec)
        dynamic_tool.__signature__ = sig          # type: ignore[attr-defined]
        dynamic_tool.__annotations__ = annotations

        mcp.tool(name=exposed_name, description=tool_spec.get("description", ""))(dynamic_tool)
        from tool_registry import register as _tool_registry_register
        _tool_registry_register(exposed_name, tool_spec, dynamic_tool)
        print(f"Registered tool: {exposed_name}")
    except Exception as exc:
        print(f"register_tool error for '{tool_spec.get('name')}': {exc}")
        traceback.print_exc()
        raise


def _spawn_env_keys(spec: dict[str, Any]) -> list[str]:
    """Env var names to refresh from MCP_ENV_FILE before spawning this provider.

    ``repository.env_keys`` has always done this.  ``package.env_keys`` extends
    it to plain package providers, which otherwise have no way to declare one:
    a value added through the UI Secrets manager reaches them only after a full
    container restart, because nothing re-reads .env into os.environ.  Commands
    that interpolate a secret themselves — ``mcp-remote --header Auth:${VAR}``,
    where mcp-remote does the substitution inside the child — need exactly this.
    """
    keys: list[str] = []
    for block in ("repository", "package"):
        for key in (spec.get(block) or {}).get("env_keys") or []:
            if key and key not in keys:
                keys.append(key)
    return keys


def _get_package_command(spec: dict[str, Any]) -> str | None:
    """Return the spawn command for package providers, or None for code providers."""
    sub = spec.get("package")
    if sub:
        return (sub.get("command") or "").strip() or None
    return None


def _get_rest_config(spec: dict[str, Any]) -> dict[str, Any] | None:
    """Return the ``rest:`` sub-dict for REST providers, or None otherwise."""
    return spec.get("rest") or None


# Tools added at run time because a package server announced
# notifications/tools/list_changed: provider name -> advertised tool names.
# Only these are ever removed again; tools declared in YAML always stay.
_runtime_tools: dict[str, set[str]] = {}
# Upstream tool names a package provider's YAML marks ``enabled: false``.
# A refresh never registers them.
_disabled_tools: dict[str, set[str]] = {}
# Process generation each provider's runtime tools were last listed from.
_runtime_generation: dict[str, int] = {}
# One refresh at a time per provider, so overlapping calls apply lists in order.
_refresh_locks: dict[str, asyncio.Lock] = {}


def _make_process_handler(
    command: str,
    tool_name: str,
    cwd: str | None = None,
    env_keys: list[str] | None = None,
    provider_name: str | None = None,
) -> Callable[..., Any]:
    """Return an async handler that proxies calls to a subprocess MCP process.

    With ``provider_name`` set, a call after which the server has announced
    ``notifications/tools/list_changed`` also re-lists its tools, registers
    the new ones and tells the calling client the tool list changed.  It also
    re-lists after the server process was respawned, if the provider has tools
    added at run time, because the new process may not offer them.
    """
    from process_runner import get_session

    async def process_handler(context: dict[str, Any], **kwargs: Any) -> Any:
        try:
            session = get_session(command, cwd=cwd, env_keys=env_keys)
            result = await session.call_tool(tool_name, kwargs)
        except Exception as exc:
            traceback.print_exc()
            return {"ok": False, "error": str(exc), "tool": tool_name}
        respawned = bool(_runtime_tools.get(provider_name or "")) and (
            _runtime_generation.get(provider_name or "") != session.generation
        )
        if provider_name and (session.tools_changed or respawned):
            try:
                await refresh_process_tools(
                    provider_name, session, command, cwd, env_keys,
                    (context or {}).get("mcp_context"),
                )
            except Exception as exc:  # noqa: BLE001 — the call itself succeeded
                print(f"Could not refresh the tool list of {provider_name}: {exc}")
                traceback.print_exc()
        return result

    process_handler.__name__ = tool_name
    return process_handler


async def refresh_process_tools(
    provider_name: str,
    session: Any,
    command: str,
    cwd: str | None,
    env_keys: list[str] | None,
    ctx: Context | None,
) -> None:
    """Sync this provider's advertised tools with what its server lists now.

    New upstream tools are registered as ``<provider>__<tool>``; tools added
    by an earlier refresh that the server no longer lists are removed.  The
    calling client is then sent ``notifications/tools/list_changed`` so it
    fetches the new list.
    """
    async with _refresh_locks.setdefault(provider_name, asyncio.Lock()):
        await _refresh_process_tools_locked(
            provider_name, session, command, cwd, env_keys, ctx
        )


async def _refresh_process_tools_locked(
    provider_name: str,
    session: Any,
    command: str,
    cwd: str | None,
    env_keys: list[str] | None,
    ctx: Context | None,
) -> None:
    session.tools_changed = False
    try:
        upstream = await session.list_tools()
    except Exception:
        # Keep the flag so the next call tries again.
        session.tools_changed = True
        raise
    listed: set[str] = set()
    added = removed = 0
    known = _runtime_tools.setdefault(provider_name, set())
    disabled = _disabled_tools.get(provider_name, set())
    from tool_registry import get as _registry_get, unregister as _registry_unregister

    try:
        for tool in upstream:
            name = tool.get("name")
            if not name or name in disabled:
                continue
            advertised = advertised_tool_name(provider_name, name)
            listed.add(advertised)
            if _registry_get(advertised) is not None:
                continue  # declared in YAML or added by an earlier refresh
            tool_spec = {
                "name": name,
                "description": tool.get("description", ""),
                "input_schema": tool.get("inputSchema") or {"type": "object", "properties": {}},
            }
            handler = _make_process_handler(
                command, name, cwd=cwd, env_keys=env_keys, provider_name=provider_name
            )
            register_tool(tool_spec, handler, advertised_name=advertised)
            known.add(advertised)
            added += 1
        for advertised in sorted(known - listed):
            try:
                # FastMCP 3+ keeps registered tools on its local provider.
                getattr(mcp, "local_provider", mcp).remove_tool(advertised)
            except Exception as exc:  # noqa: BLE001 — already gone: just forget it
                print(f"Tool {advertised} was not registered any more: {exc}")
            _registry_unregister(advertised)
            known.discard(advertised)
            removed += 1
    except Exception:
        # Retry the whole sync on the next call rather than leave it half done.
        session.tools_changed = True
        raise
    _runtime_generation[provider_name] = session.generation
    print(f"Tool list of {provider_name} changed: {added} added, {removed} removed")
    if not (added or removed):
        return
    if ctx is not None:
        from mcp import types as mcp_types

        try:
            await ctx.send_notification(mcp_types.ToolListChangedNotification())
        except Exception as exc:  # noqa: BLE001 — still tell the other listeners
            print(f"Could not tell the calling client that {provider_name}'s tools changed: {exc}")
    notify_all = getattr(mcp, "notify_tools_changed", None)
    if notify_all is not None:
        await notify_all()


def repository_workdir(provider_name: str, spec: dict[str, Any]) -> str | None:
    """Return the workdir path for a repository provider, or None for non-repo specs.

    If the YAML explicitly sets ``repository.workdir`` it wins; otherwise the
    path is derived from ``REPOS_DIR / normalize_provider_name(provider_name)``.
    """
    repo = spec.get("repository") or {}
    if not repo:
        return None
    explicit = (repo.get("workdir") or "").strip()
    if explicit:
        return explicit
    safe = normalize_provider_name(provider_name) or "repo"
    return str(REPOS_DIR / safe)


def materialize_repository(spec: dict[str, Any]) -> None:
    """Clone the repo (if absent) and run build_commands.  Idempotent.

    Called on every server start so that ephemeral containers (Docker) end up
    with a freshly-built workdir.  If ``<workdir>/.git`` already exists the
    clone is replaced with ``git -C <workdir> pull`` so persistent volumes
    pick up upstream changes without losing build artefacts.
    """
    repo = spec.get("repository") or {}
    if not repo:
        return
    source_path = spec.get("_config_path", "<unknown>")
    provider_name = Path(source_path).stem if source_path != "<unknown>" else "repo"
    url = (repo.get("url") or "").strip()
    if not url:
        raise ValueError(f"repository.url is required in {source_path}")
    ref = (repo.get("ref") or "").strip()
    workdir = repository_workdir(provider_name, spec)
    assert workdir is not None
    build_commands = list(repo.get("build_commands") or [])
    env_keys = list(repo.get("env_keys") or [])

    try:
        wd_path = Path(workdir)
        wd_path.parent.mkdir(parents=True, exist_ok=True)

        if (wd_path / ".git").exists():
            print(f"Updating repository in {workdir} (git pull)")
            subprocess.run(["git", "-C", workdir, "pull", "--ff-only"], check=True)
        else:
            print(f"Cloning {url} into {workdir}")
            subprocess.run(["git", "clone", url, workdir], check=True)

        if ref:
            print(f"Checking out ref {ref} in {workdir}")
            subprocess.run(["git", "-C", workdir, "checkout", ref], check=True)

        # Materialise <workdir>/.env from os.environ BEFORE running build
        # commands.  Some servers (e.g. those using `tsx --env-file=.env`)
        # require the file to exist when the build script runs.  Missing
        # values are skipped — the build may still fail but on subsequent
        # restarts (after the user fills secrets in the UI) it will succeed.
        if env_keys:
            write_workdir_env_file(workdir, env_keys)

        for cmd in build_commands:
            if not cmd:
                continue
            print(f"Running build command in {workdir}: {cmd}")
            try:
                subprocess.run(
                    shlex.split(cmd),
                    cwd=workdir,
                    check=True,
                    timeout=BUILD_COMMAND_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                raise RuntimeError(
                    f"Build command timed out after {BUILD_COMMAND_TIMEOUT}s: {cmd!r}. "
                    "Build commands must terminate — if this is a long-running "
                    "server command (e.g. `npm run start:dev`), move it to the "
                    "Spawn command field instead."
                )
    except Exception as exc:
        print(f"materialize_repository error in {source_path}: {exc}")
        traceback.print_exc()
        raise


def write_workdir_env_file(workdir: str, env_keys: list[str]) -> Path:
    """Write a ``.env`` inside ``workdir`` populated from ``os.environ``.

    Only keys with a non-empty value are written.  Used by
    ``materialize_repository`` so dotenv-style loaders inside the cloned
    repo pick up secrets supplied via the proxy's Secrets UI.
    """
    target = Path(workdir) / ".env"
    target.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for key in env_keys:
        val = os.environ.get(key)
        if val:
            lines.append(f"{key}={val}")
    target.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return target


def build_tool_handlers(
    spec: dict[str, Any],
) -> "dict[str, tuple[dict[str, Any], Callable[..., Any]]]":
    """Build the real handler for every enabled tool in one provider spec.

    Returns an ordered mapping of advertised tool name
    (``<provider>__<tool>``) → ``(tool_spec, handler)``.  This is the
    setup-dependent half of registration: it execs the code block for code
    providers (so their declared ``requirements`` must already be installed)
    and wires subprocess / REST handlers for the other provider kinds.

    Kept separate from registration so the gated-stub flow can register tools
    up front (from the YAML alone) and resolve these real handlers later on a
    background thread once setup has finished.
    """
    source_path = spec.get("_config_path", "<unknown>")
    provider_name = Path(source_path).stem if source_path != "<unknown>" else ""
    rest_config = _get_rest_config(spec)
    command = _get_package_command(spec)
    # Repository providers piggy-back on the package code path; the only
    # difference is that their subprocess is spawned with cwd=<workdir>
    # and env enriched with the repository.env_keys declared in YAML.
    cwd = repository_workdir(provider_name, spec)
    env_keys = _spawn_env_keys(spec)

    handlers: dict[str, tuple[dict[str, Any], Callable[..., Any]]] = {}

    if rest_config is not None:
        # ── REST provider ─────────────────────────────────────────────────
        # Each tool maps 1:1 to an endpoint (matched by name).  Endpoints are
        # concrete by this point (OpenAPI specs are expanded into endpoints at
        # create time by the frontend), so registration is network-free.
        from rest_provider import _make_rest_handler

        endpoints = {e.get("name"): e for e in (rest_config.get("endpoints") or [])}
        for tool_spec in spec.get("tools", []):
            tool_name = tool_spec.get("name", "<unnamed>")
            if not tool_is_enabled(tool_spec):
                print(f"Skipping disabled tool: {advertised_tool_name(provider_name, tool_name)}")
                continue
            endpoint_spec = endpoints.get(tool_name)
            if endpoint_spec is None:
                raise ValueError(
                    f"REST tool '{tool_name}' in {source_path} has no matching "
                    f"endpoint (rest.endpoints[].name must equal the tool name)"
                )
            handler = _make_rest_handler(endpoint_spec, rest_config, provider_name)
            handlers[advertised_tool_name(provider_name, tool_name)] = (tool_spec, handler)

    elif command is not None:
        # ── package provider (npx / uvx / python -m / any binary) ──────────
        disabled = _disabled_tools[provider_name] = set()
        for tool_spec in spec.get("tools", []):
            tool_name = tool_spec.get("name", "<unnamed>")
            if not tool_is_enabled(tool_spec):
                disabled.add(tool_name)
                print(f"Skipping disabled tool: {advertised_tool_name(provider_name, tool_name)}")
                continue
            handler = _make_process_handler(
                command, tool_name, cwd=cwd, env_keys=env_keys, provider_name=provider_name
            )
            handlers[advertised_tool_name(provider_name, tool_name)] = (tool_spec, handler)

    else:
        # ── code provider ─────────────────────────────────────────────────
        import code_auth

        namespace = exec_provider_code(spec)
        tools = spec.get("tools", [])
        managed_auth = code_auth.get_code_auth(spec)
        if not tools:
            print(f"Warning: no tools declared in {source_path}")
            return handlers

        for tool_spec in tools:
            tool_name = tool_spec.get("name", "<unnamed>")
            if not tool_is_enabled(tool_spec):
                print(f"Skipping disabled tool: {advertised_tool_name(provider_name, tool_name)}")
                continue
            function_name = tool_spec.get("function")
            if not function_name:
                raise ValueError(
                    f"Tool '{tool_name}' in {source_path} is missing required 'function' field"
                )
            handler = namespace.get(function_name)
            if handler is None:
                raise RuntimeError(
                    f"Function '{function_name}' (tool '{tool_name}') not found "
                    f"in the code block of {source_path}"
                )
            if managed_auth is not None:
                # Opt-in managed sign-in: resolve the credential before each
                # call and inject it as auth.inject_as (see code_auth.py).
                handler = code_auth.wrap_handler(
                    provider_name, managed_auth, handler, tool_spec, tools
                )
            handlers[advertised_tool_name(provider_name, tool_name)] = (tool_spec, handler)

    return handlers


def register_provider(spec: dict[str, Any]) -> None:
    """Register all tools declared in one provider spec.

    The advertised name of each tool is ``<provider>__<tool>``, where
    ``<provider>`` comes from the YAML filename (normalized via
    ``normalize_provider_name``).  Tools whose spec carries
    ``enabled: false`` are skipped entirely — they remain in the YAML so
    they can be flipped back on without re-typing the schema.
    """
    source_path = spec.get("_config_path", "<unknown>")
    try:
        for advertised_name, (tool_spec, handler) in build_tool_handlers(spec).items():
            register_tool(tool_spec, handler, advertised_name=advertised_name)
    except Exception as exc:
        print(f"register_provider error in {source_path}: {exc}")
        traceback.print_exc()
        raise


def run_provider_setup(spec: dict[str, Any]) -> None:
    """Install requirements and run setup commands declared in a provider spec.

    Runs synchronously at startup so that every ``docker restart`` re-executes
    the setup steps. pip is a no-op when packages are already installed.
    """
    source_path = spec.get("_config_path", "<unknown>")
    try:
        # Repository providers clone + build before requirements / setup_commands
        # so that build artefacts are present when the MCP subprocess is spawned.
        materialize_repository(spec)
        for req in spec.get("requirements", []):
            if not req:
                continue
            print(f"Installing requirement '{req}' for {source_path}")
            subprocess.run(
                [sys.executable, "-m", "pip", "install", req],
                check=True,
            )
        for cmd in spec.get("setup_commands", []):
            if not cmd:
                continue
            print(f"Running setup command: {cmd}")
            subprocess.run(shlex.split(cmd), check=True)
    except Exception as exc:
        print(f"run_provider_setup error in {source_path}: {exc}")
        traceback.print_exc()
        raise


# ---------------------------------------------------------------------------
# Built-in tools (always available, no YAML config required)
# ---------------------------------------------------------------------------

def register_builtin_tools() -> None:
    """Register the mcpproxy__listfiles / getfile / deletefile utility tools.

    These tools expose the files directory (default: ``/app/files``, override
    with ``MCPPROXY_FILES_DIR``) to LLMs, giving them a way to retrieve the
    screenshots, JSON snapshots, and other files produced by package providers
    such as the Playwright MCP server, and to clean those artefacts up
    afterwards.  They are always registered regardless of what YAML providers
    are loaded, with one exception: ``mcpproxy__deletefile`` is the only
    built-in that mutates the filesystem, and it is skipped when
    ``MCPPROXY_ENABLE_DELETEFILE`` is set to ``0``.
    """
    try:
        from builtin_tools import delete_file, get_file, list_files

        register_tool(
            {
                "name": "mcpproxy__listfiles",
                "description": (
                    "List files and directories inside the mcpproxy files directory "
                    "(default: /app/files, override with MCPPROXY_FILES_DIR). "
                    "Use this to discover screenshots, JSON snapshots, and other files "
                    "produced by package providers such as the Playwright MCP server. "
                    "Pass a subdirectory path to drill down. "
                    "Each returned entry has a 'path' field (relative to the base "
                    "files directory) — pass that value directly to mcpproxy__getfile "
                    "to read the file, or to mcpproxy__deletefile to remove it. "
                    "Do NOT use just the 'name' (basename) for "
                    "nested entries, or the file will not be found."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": (
                                "Subdirectory to list, relative to the base files directory. "
                                "Omit or pass an empty string to list the root."
                            ),
                            "default": "",
                        },
                        "recursive": {
                            "type": "boolean",
                            "description": (
                                "If true (default), also list files inside subdirectories. "
                                "Directories themselves are still listed as entries with "
                                "type='directory'. Symlinks to directories are not followed. "
                                "Set to false for a shallow (one-level) listing."
                            ),
                            "default": True,
                        },
                        "max_depth": {
                            "type": "integer",
                            "description": (
                                "Maximum recursion depth when recursive=true "
                                "(1 = immediate children only). Omit for unlimited."
                            ),
                            "minimum": 1,
                        },
                    },
                    "required": [],
                },
            },
            list_files,
        )

        register_tool(
            {
                "name": "mcpproxy__getfile",
                "description": (
                    "Read the contents of a file from the mcpproxy files directory "
                    "(default: /app/files). "
                    "Returns UTF-8 text for text files (JSON, HTML, Markdown, …) or "
                    "base64-encoded bytes for binary files (PNG screenshots, …). "
                    "Use mcpproxy__listfiles first to discover available file paths."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path to the file, relative to the base files directory.",
                        },
                        "encoding": {
                            "type": "string",
                            "description": (
                                "How to encode the returned content. "
                                "'auto' (default) tries UTF-8 and falls back to base64. "
                                "'text' forces UTF-8 (error on binary). "
                                "'base64' always returns base64 (safe for images)."
                            ),
                            "default": "auto",
                        },
                    },
                    "required": ["path"],
                },
            },
            get_file,
        )

        registered = ["mcpproxy__listfiles", "mcpproxy__getfile"]

        if _delete_file_enabled():
            register_tool(
                {
                    "name": "mcpproxy__deletefile",
                    "description": (
                        "Permanently delete a single file from the mcpproxy files "
                        "directory (default: /app/files). "
                        "There is no undo and no trash — the file is gone. "
                        "An empty directory can also be removed; a directory that "
                        "still has contents is refused, so delete its files one at "
                        "a time first. "
                        "Deleting a symlink removes the link only and leaves what it "
                        "points at untouched. "
                        "Use mcpproxy__listfiles to discover paths and pass an "
                        "entry's 'path' value verbatim; do not guess a path or use "
                        "just the 'name' (basename) of a nested entry."
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": (
                                    "Path to the file, empty directory, or symlink "
                                    "to delete, relative to the base files directory."
                                ),
                            },
                        },
                        "required": ["path"],
                    },
                },
                delete_file,
            )
            registered.append("mcpproxy__deletefile")

        print(f"Registered built-in tools: {', '.join(registered)}")
    except Exception as exc:
        print(f"register_builtin_tools error: {exc}")
        traceback.print_exc()
        raise


# ---------------------------------------------------------------------------
# Load all providers at import time
# ---------------------------------------------------------------------------

register_builtin_tools()

# One bad provider must not crash startup — log and continue.  Providers whose
# setup fails (e.g. a build command exits non-zero) are still registered if
# register_provider succeeded; broken tool invocations will surface the error
# at call time rather than preventing the whole server from coming up.

def bootstrap_provider(provider_spec: dict[str, Any]) -> None:
    """Run a provider's setup, then register it.  Never raises.

    Setup (pip requirements / build / setup_commands) runs first because a
    code provider whose code block imports its declared ``requirements`` at
    module level cannot exec until they are installed.  A setup failure does
    not block registration — the tools are still advertised and surface the
    error at call time instead of keeping the whole server down.
    """
    source_path = provider_spec.get("_config_path", "<unknown>")
    try:
        run_provider_setup(provider_spec)
    except Exception as exc:
        print(
            f"Provider {source_path}: setup failed ({exc}). "
            "Tools will still be registered but may not work until the "
            "build / requirements / setup_commands are fixed (see the editor)."
        )
        traceback.print_exc()
    try:
        register_provider(provider_spec)
    except Exception as exc:
        print(f"Skipping provider {source_path} — register_provider failed: {exc}")
        traceback.print_exc()


# ---------------------------------------------------------------------------
# Background (non-blocking) startup
# ---------------------------------------------------------------------------
#
# With background setup enabled (the default) every provider's tools are
# registered immediately as *gated stubs* built from the YAML alone, then the
# slow setup (pip / build / setup_commands) runs on a background thread.  A tool
# called while its provider is still installing returns a retry directive
# instead of failing; once setup finishes the same registered tool transparently
# delegates to the provider's real handler.

import provider_status


def register_gated_provider(spec: dict[str, Any], state: provider_status.ProviderState) -> None:
    """Register every enabled tool of ``spec`` as a stub gated on ``state``.

    The stub is built from the YAML tool list only (no pip/exec/network), so it
    is safe to call before the provider's dependencies are installed.  Each
    stub's handler consults ``state``: while ``PENDING`` it returns a retry
    directive, when ``READY`` it delegates to ``state.handlers[advertised_name]``,
    and when ``FAILED`` it surfaces the setup error.
    """
    source_path = spec.get("_config_path", "<unknown>")
    provider_name = Path(source_path).stem if source_path != "<unknown>" else ""
    try:
        for tool_spec in spec.get("tools", []):
            tool_name = tool_spec.get("name", "<unnamed>")
            advertised_name = advertised_tool_name(provider_name, tool_name)
            if not tool_is_enabled(tool_spec):
                print(f"Skipping disabled tool: {advertised_name}")
                continue
            register_tool(
                tool_spec,
                _make_gate_handler(state, advertised_name),
                advertised_name=advertised_name,
            )
    except Exception as exc:
        print(f"register_gated_provider error in {source_path}: {exc}")
        traceback.print_exc()
        # Re-raised, like register_provider: swallowing it here let the caller
        # record the provider as loaded even though only some of its tools were
        # registered, so a later reload saw no change and never retried.
        raise


def _make_gate_handler(
    state: provider_status.ProviderState, advertised_name: str
) -> Callable[..., Any]:
    """Return a handler that dispatches based on ``state.status``."""

    async def gate(context: dict[str, Any], **kwargs: Any) -> Any:
        if state.status == provider_status.READY:
            handler = state.handlers.get(advertised_name)
            if handler is None:
                return {
                    "ok": False,
                    "tool": advertised_name,
                    "error": f"Provider '{state.name}' is ready but tool '{advertised_name}' has no handler.",
                }
            return await handler(context=context, **kwargs)
        if state.status == provider_status.FAILED:
            return {
                "ok": False,
                "tool": advertised_name,
                "status": "failed",
                "error": f"Provider '{state.name}' failed to initialize: {state.error}",
            }
        # PENDING — setup still running in the background.
        return {
            "ok": False,
            "tool": advertised_name,
            "status": "initializing",
            "retry_after_seconds": INIT_RETRY_SECONDS,
            "message": (
                f"Tool '{advertised_name}' is not ready yet — provider "
                f"'{state.name}' is still installing its dependencies. "
                f"Wait ~{INIT_RETRY_SECONDS}s and call this tool again."
            ),
        }

    gate.__name__ = advertised_name
    return gate


def _resolve_provider(spec: dict[str, Any], state: provider_status.ProviderState) -> None:
    """Run a provider's setup then build its real handlers, flipping ``state``.

    Mirrors ``bootstrap_provider`` semantics: a setup failure is logged but does
    not stop handler construction (package/REST handlers don't need setup, and a
    code provider may still import already-present modules).  Only a failure to
    build the handlers themselves marks the provider ``FAILED``.
    """
    source_path = spec.get("_config_path", "<unknown>")

    def _stale() -> bool:
        # A reload replaced or removed this provider while it was setting up.
        return getattr(state, "stale", False)

    if _stale():
        return
    try:
        run_provider_setup(spec)
    except Exception as exc:
        print(
            f"Provider {source_path}: setup failed ({exc}). "
            "Tools are registered but may not work until the "
            "build / requirements / setup_commands are fixed (see the editor)."
        )
        traceback.print_exc()
    if _stale():
        return
    try:
        state.handlers = {
            name: handler for name, (_spec, handler) in build_tool_handlers(spec).items()
        }
        state.status = provider_status.READY
        print(f"Provider '{state.name}' ready ({len(state.handlers)} tool(s)).")
    except Exception as exc:
        state.status = provider_status.FAILED
        state.error = str(exc)
        print(f"Provider '{state.name}' failed to initialize: {exc}")
        traceback.print_exc()


def _background_bootstrap(
    specs: list[dict[str, Any]],
    states: dict[str, provider_status.ProviderState],
) -> None:
    """Resolve every provider sequentially off the request path."""
    for spec in specs:
        source_path = spec.get("_config_path", "<unknown>")
        provider_name = Path(source_path).stem if source_path != "<unknown>" else ""
        state = states.get(provider_name)
        if state is None:
            continue
        _resolve_provider(spec, state)


# Specs whose background setup __main__ kicks off after the server is listening.
_PENDING_SPECS: list[dict[str, Any]] = []
_PENDING_STATES: dict[str, provider_status.ProviderState] = {}

# provider name -> (spec fingerprint, spec, advertised tool names), for reload.
_loaded_providers: dict[str, tuple[str, dict[str, Any], set[str]]] = {}
# A spawned server must not receive the credentials these specs declare.
process_runner.provider_specs_source = lambda: [entry[1] for entry in list(_loaded_providers.values())]


def _provider_key(spec: dict[str, Any]) -> str:
    source_path = spec.get("_config_path", "<unknown>")
    return Path(source_path).stem if source_path != "<unknown>" else ""


def _fingerprint(spec: dict[str, Any]) -> str:
    import json

    return json.dumps(spec, sort_keys=True, default=str)


def _note_loaded(spec: dict[str, Any]) -> None:
    name = _provider_key(spec)
    names = {
        advertised_tool_name(name, t.get("name", "<unnamed>"))
        for t in spec.get("tools", [])
        if tool_is_enabled(t)
    }
    _loaded_providers[name] = (_fingerprint(spec), spec, names)


def _unload_provider(name: str) -> None:
    """Drop a provider's tools and live subprocess sessions."""
    from process_runner import kill_sessions_for
    from tool_registry import unregister as _registry_unregister

    _fp, spec, names = _loaded_providers.pop(name)
    names = names | _runtime_tools.pop(name, set())
    _disabled_tools.pop(name, None)
    _runtime_generation.pop(name, None)
    for advertised in names:
        try:
            getattr(mcp, "local_provider", mcp).remove_tool(advertised)
        except Exception as exc:  # noqa: BLE001 - already gone
            print(f"Tool {advertised} was not registered any more: {exc}")
        _registry_unregister(advertised)
    command = _get_package_command(spec)
    if command:
        kill_sessions_for(command)


def _start_bootstrap(specs: list[dict[str, Any]], states: dict[str, Any]) -> None:
    threading.Thread(
        target=_background_bootstrap, args=(specs, states), daemon=True, name="provider-reload"
    ).start()


_reload_lock = threading.Lock()


def reload_providers() -> dict[str, Any]:
    """Serialised wrapper: concurrent restarts run one after another."""
    with _reload_lock:
        return _reload_providers_locked()


def _reload_providers_locked() -> dict[str, Any]:
    """Re-read the tool YAMLs and apply the difference without exiting.

    New providers are registered, edited ones are unloaded and registered again
    (their subprocesses are killed and respawn on the next call), deleted ones
    are removed, and unchanged ones are left alone.  Server-level settings read
    at import (ports, env file, server name) still need a container restart.
    """
    errors: dict[str, str] = {}
    specs = {_provider_key(s): s for s in load_provider_specs(CONFIG_DIR, errors)}
    # A provider whose file cannot be read now is not deleted: the last good
    # registration keeps running and the file's reason goes into `errors`, so a
    # typo takes a tool out of the advertised list but never silently unloads a
    # working one.  At startup there is nothing to keep, and the skip stands.
    for name, reason in errors.items():
        if name in _loaded_providers:
            _fp, spec, _names = _loaded_providers[name]
            specs[name] = spec
            print(f"reload_providers: keeping '{name}' from its last loaded copy ({reason})")
    removed = sorted(set(_loaded_providers) - set(specs))
    changed = sorted(
        n for n, s in specs.items()
        if n in _loaded_providers and _loaded_providers[n][0] != _fingerprint(s)
    )
    added = sorted(set(specs) - set(_loaded_providers))
    for name in removed + changed:
        try:
            _unload_provider(name)
        except Exception as exc:  # noqa: BLE001 - keep going with the rest
            errors[name] = f"unload failed: {exc}"
            _loaded_providers.pop(name, None)
        old_state = provider_status.get(name)
        if old_state is not None:
            old_state.stale = True
        provider_status.clear_state(name)
    pending, states = [], {}
    for name in changed + added:
        spec = specs[name]
        try:
            if _background_setup_enabled():
                state = provider_status.ProviderState(name=name)
                provider_status.set_state(state)
                register_gated_provider(spec, state)
                pending.append(spec)
                states[name] = state
            else:
                bootstrap_provider(spec)
            _note_loaded(spec)
        except Exception as exc:  # noqa: BLE001
            # Leave it out of _loaded_providers so the next reload retries it.
            errors[name] = f"register failed: {exc}"
            _loaded_providers.pop(name, None)
            provider_status.clear_state(name)
    if pending:
        _start_bootstrap(pending, states)
    return {"added": added, "changed": changed, "removed": removed, "errors": errors}


import tool_registry as _tool_registry_mod

_tool_registry_mod.reloader = reload_providers

if _background_setup_enabled():
    for provider_spec in load_provider_specs(CONFIG_DIR):
        _source_path = provider_spec.get("_config_path", "<unknown>")
        _provider_name = Path(_source_path).stem if _source_path != "<unknown>" else ""
        _state = provider_status.ProviderState(name=_provider_name)
        provider_status.set_state(_state)
        register_gated_provider(provider_spec, _state)
        _note_loaded(provider_spec)
        _PENDING_SPECS.append(provider_spec)
        _PENDING_STATES[_provider_name] = _state
else:
    # Opt-out: original synchronous behaviour (setup blocks server startup).
    for provider_spec in load_provider_specs(CONFIG_DIR):
        bootstrap_provider(provider_spec)
        _note_loaded(provider_spec)


# ---------------------------------------------------------------------------
# Remote OAuth-bridge warm-up
# ---------------------------------------------------------------------------

def _remote_bridge_commands() -> list[tuple[str, str, list[str]]]:
    """Return ``(provider_name, command, env_keys)`` for every mcp-remote bridge.

    These are the providers whose OAuth token cache benefits from being warmed
    on startup so the access token refreshes silently (and any needed
    re-authorization is surfaced) before the first tool call.  The name lets a
    warm-up failure be attributed to a provider, and env_keys lets the spawn see
    secrets that reached .env after this process started.
    """
    bridges: list[tuple[str, str, list[str]]] = []
    for spec in load_provider_specs(CONFIG_DIR):
        command = _get_package_command(spec)
        if command and "mcp-remote" in command:
            name = Path(spec.get("_config_path", "")).stem or "remote"
            bridges.append((name, command, _spawn_env_keys(spec)))
    return bridges


def _declared_callback_ports() -> list[int]:
    """Callback ports the configured mcp-remote bridges ask for.  Never raises."""
    ports: list[int] = []
    try:
        from oauth_callback_relay import callback_port_from_command

        for _name, command, _env_keys in _remote_bridge_commands():
            port = callback_port_from_command(command)
            if port and port not in ports:
                ports.append(port)
    except Exception as exc:  # noqa: BLE001 — forwarding is best-effort
        print(f"[mcpproxy] could not read declared callback ports: {exc}")
    return ports


def _warm_remote_providers(wait_for: "threading.Thread | None" = None) -> None:
    """Introspect each mcp-remote bridge once at startup.

    A throwaway introspect spawns the bridge, which — with a valid cache —
    refreshes the on-disk OAuth token silently (the real, lazily-created session
    then picks it up on first call).  When re-authorization is required the
    bridge prints an authorization URL that ``process_runner`` scrapes into
    ``pending_auth_urls`` and logs, so the UI banner can surface it instead of
    the user discovering it only on the first failed tool call.  Disable with
    MCPPROXY_WARM_REMOTE=0.
    """
    bridges = _remote_bridge_commands()
    if not bridges:
        return
    import asyncio

    from process_runner import bridge_errors, introspect

    if wait_for is not None:
        # A bridge can depend on its provider's setup_commands having run — the
        # file passed to --static-oauth-client-info, or a repository build that
        # produces the binary.  Warming before that finishes fails for a reason
        # that has nothing to do with the bridge, records a bridge_error the UI
        # then displays, and is not retried until the refresh interval (an hour
        # by default).  Waiting costs nothing: this already runs off the
        # serving path, on its own thread.
        print("[mcpproxy] waiting for provider setup before warming remote bridges")
        wait_for.join()

    async def _warm_one(name: str, command: str, env_keys: list[str]) -> None:
        print(f"[mcpproxy] warming mcp-remote bridge: {name}")
        try:
            await introspect(command, env_keys=env_keys)
            print(f"[mcpproxy] token cache ready for: {name}")
        except Exception as exc:  # noqa: BLE001 — best-effort warm-up
            # process_runner has already recorded an actionable reason in
            # bridge_errors for the UI; repeat it here so the log says what
            # to do rather than only that something closed stdout.
            reason = bridge_errors.get(command)
            print(f"[mcpproxy] warm-up for provider '{name}' did not complete: {exc}")
            if reason:
                print(f"[mcpproxy] provider '{name}': {reason}")

    async def _warm_all() -> None:
        # Concurrently, not one after another.  A bridge that needs a browser
        # holds its spawn open for the whole --auth-timeout window, and warming
        # sequentially meant one such provider stopped every later one from
        # being warmed at all — they stayed in neither pending_auth_urls nor
        # authenticated_commands, so the UI reported them as "unknown" for as
        # long as the human took.  Each spawn is a separate process and the
        # concurrency guard is per command, so there is nothing to serialise.
        await asyncio.gather(
            *(_warm_one(name, command, env_keys) for name, command, env_keys in bridges)
        )

    try:
        asyncio.run(_warm_all())
    except Exception as exc:  # noqa: BLE001
        print(f"_warm_remote_providers error: {exc}")
        traceback.print_exc()


# How often to silently re-warm mcp-remote bridges.  mcp-remote refreshes an
# access token when it is used, so a bridge nobody calls for days can let its
# refresh token lapse and require a browser round-trip that a periodic touch
# would have avoided.  0 disables the loop.
REFRESH_INTERVAL_SECONDS = float(os.environ.get("MCPPROXY_REFRESH_INTERVAL", "3600"))


async def refresh_remote_providers_once() -> None:
    """Re-warm every mcp-remote bridge that is not already mid-flow.

    Concurrently, for the same reason as the startup warm-up: one bridge that
    needs a browser must not stall renewal of all the others.
    """
    import asyncio

    from process_runner import ConcurrentSpawnError, introspect, pending_auth_urls

    async def _refresh_one(name: str, command: str, env_keys: list[str]) -> None:
        if command in pending_auth_urls:
            return  # a human is mid-flow; leave their link valid
        try:
            await introspect(command, env_keys=env_keys)
        except ConcurrentSpawnError:
            pass  # another spawn is already doing this work
        except Exception as exc:  # noqa: BLE001 — best-effort renewal
            print(f"[mcpproxy] refresh for provider '{name}' did not complete: {exc}")

    await asyncio.gather(
        *(
            _refresh_one(name, command, env_keys)
            for name, command, env_keys in _remote_bridge_commands()
        )
    )


def _refresh_remote_providers_forever() -> None:
    """Keep mcp-remote bridges authenticated without the user noticing.

    Each pass re-spawns every bridge that is not already mid-flow; mcp-remote
    renews from its cached refresh token and exits quietly.  Only when it cannot
    does it print an authorization URL, which is what surfaces the banner — so a
    prompt reaching the user means autonomous renewal genuinely failed, not that
    nothing was tried.

    Bridges currently awaiting authorization are skipped rather than restarted:
    re-spawning one would invalidate the link the user is part-way through and
    strand the callback they are about to deliver.
    """
    import asyncio
    import time

    while True:
        time.sleep(REFRESH_INTERVAL_SECONDS)
        try:
            asyncio.run(refresh_remote_providers_once())
        except Exception as exc:  # noqa: BLE001
            print(f"_refresh_remote_providers_forever error: {exc}")


def _refresh_remote_enabled() -> bool:
    return _warm_remote_enabled() and REFRESH_INTERVAL_SECONDS > 0


def _warm_remote_enabled() -> bool:
    return os.environ.get("MCPPROXY_WARM_REMOTE", "1").strip().lower() not in (
        "0", "false", "no", "off", ""
    )


def _rest_oauth_providers() -> list[tuple[str, dict[str, Any]]]:
    """Return (provider_name, rest_config) for every OAuth-backed REST provider."""
    out: list[tuple[str, dict[str, Any]]] = []
    for spec in load_provider_specs(CONFIG_DIR):
        rest_config = _get_rest_config(spec)
        if not rest_config:
            continue
        auth_type = ((rest_config.get("auth") or {}).get("type") or "none").strip()
        if auth_type in ("client_credentials", "authorization_code"):
            name = Path(spec.get("_config_path", "")).stem or "rest"
            out.append((name, rest_config))
    return out


def _code_auth_warm_providers() -> list[tuple[str, dict[str, Any]]]:
    """Return (provider_name, auth) for every code provider with managed auth."""
    import code_auth

    out: list[tuple[str, dict[str, Any]]] = []
    for spec in load_provider_specs(CONFIG_DIR):
        auth = code_auth.get_code_auth(spec)
        if auth is not None:
            out.append((Path(spec.get("_config_path", "")).stem or "code", auth))
    return out


def _warm_rest_providers() -> None:
    """Warm OAuth tokens for REST providers once at startup.

    For ``client_credentials`` this fetches and caches the token (validating the
    client id/secret early).  For ``authorization_code`` it checks the on-disk
    cache and, when no usable token exists, surfaces the authorization URL via
    ``pending_rest_auth`` (so the UI banner shows it before the first failed tool
    call) instead of raising.  Disable with MCPPROXY_WARM_REMOTE=0.

    ``auth.warm_on_start: false`` keeps the silent refresh of an existing token
    but never starts a sign-in at boot, so restarts do not fill the banner; the
    sign-in starts on first use instead.  REST providers default to ``true``
    (unchanged behavior) and code providers with managed ``auth:`` to ``false``.
    Device-code sign-ins are never started at boot (their codes expire).
    """
    targets: list[tuple[str, dict[str, Any], bool]] = []
    for name, rest_config in _rest_oauth_providers():
        auth = rest_config.get("auth") or {}
        targets.append((name, rest_config, auth.get("warm_on_start", True) is not False))
    try:
        code_providers = _code_auth_warm_providers()
    except Exception as exc:  # noqa: BLE001 — never block REST warm-up
        print(f"_warm_rest_providers: code provider discovery failed: {exc}")
        code_providers = []
    for name, auth in code_providers:
        if (auth.get("type") or "").strip() in ("client_credentials", "authorization_code"):
            targets.append((name, {"auth": auth}, auth.get("warm_on_start", False) is True))
        elif (auth.get("type") or "").strip() == "device_code":
            print(f"[mcpproxy] device-code provider '{name}': sign-in starts on first use or from the UI")
    if not targets:
        return
    import asyncio

    from rest_provider import NeedsAuthorization, resolve_rest_auth

    async def _warm_all() -> None:
        for name, rest_config, begin in targets:
            print(f"[mcpproxy] warming OAuth provider: {name}")
            try:
                resolver = resolve_rest_auth(name, rest_config)
                # fetch/refresh the token (or publish auth URL when ``begin``)
                await resolver.apply({}, begin_if_needed=begin)
                print(f"[mcpproxy] token ready for provider: {name}")
            except NeedsAuthorization as exc:
                if exc.auth_url:
                    print(f"[mcpproxy] provider '{name}' needs authorization: {exc.auth_url}")
                else:
                    print(f"[mcpproxy] provider '{name}' is not signed in; sign-in starts on first use")
            except Exception as exc:  # noqa: BLE001 — best-effort warm-up
                print(f"[mcpproxy] warm-up for provider '{name}' did not complete: {exc}")

    try:
        asyncio.run(_warm_all())
    except Exception as exc:  # noqa: BLE001
        print(f"_warm_rest_providers error: {exc}")
        traceback.print_exc()


def _oauth_bootstrap_providers() -> list[tuple[str, dict[str, Any]]]:
    """Return (provider_name, oauth_cfg) for every provider with an oauth: block."""
    out: list[tuple[str, dict[str, Any]]] = []
    for spec in load_provider_specs(CONFIG_DIR):
        oauth_cfg = spec.get("oauth") or {}
        if oauth_cfg.get("type"):
            name = Path(spec.get("_config_path", "")).stem or "oauth"
            out.append((name, oauth_cfg))
    return out


def _warm_oauth_providers() -> None:
    """Check provider-declared OAuth token files once at startup.

    A token file with a refresh_token counts as ready (the provider's own
    client libraries refresh at call time).  Otherwise the consent URL is
    published to the pending-auth banner so the user can authorize from the
    UI before the first failed tool call.  Disable with MCPPROXY_WARM_REMOTE=0.
    """
    providers = _oauth_bootstrap_providers()
    if not providers:
        return
    import asyncio

    import oauth_bootstrap

    async def _warm_all() -> None:
        for name, oauth_cfg in providers:
            await oauth_bootstrap.warm_provider(name, oauth_cfg)

    try:
        asyncio.run(_warm_all())
    except Exception as exc:  # noqa: BLE001
        print(f"_warm_oauth_providers error: {exc}")
        traceback.print_exc()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _run_ui() -> None:
    try:
        from frontend.app import create_app
        ui_app = create_app()
        uvicorn.run(ui_app, host=UI_HOST, port=UI_PORT, log_level="warning")
    except Exception as exc:
        print(f"UI server error: {exc}")
        traceback.print_exc()


if __name__ == "__main__":
    try:
        # mcp-remote binds OAuth callbacks to container loopback. Published
        # Docker traffic arrives on a non-loopback interface, so opt-in
        # forwarders bridge the published port to that loopback listener.
        from callback_forwarder import start_callback_forwarders_from_env

        # The UI first: starting a thread is instant, whereas the forwarder setup
        # below resolves this host's addresses and can stall on DNS.  The web app
        # must come up immediately and stay responsive while everything else
        # initializes.
        ui_thread = threading.Thread(target=_run_ui, daemon=True, name="ui-server")
        ui_thread.start()
        print(f"UI server starting on http://{UI_HOST}:{UI_PORT}")
        # Then the callback forwarders — still before anything slow (dependency
        # installs, provider bootstrap, bridge warm-up), so a callback arriving
        # during startup has a listener to reach.  Ports come from the
        # environment *and* from what the providers declare, so the two cannot
        # silently disagree.
        _callback_forwarders = start_callback_forwarders_from_env(
            _declared_callback_ports()
        )
        if _PENDING_SPECS:
            # Run provider setup (pip / build / setup_commands) in the background
            # so the MCP server below starts serving immediately.  Until each
            # provider is ready its tools return a retry directive.
            bootstrap_thread = threading.Thread(
                target=_background_bootstrap,
                args=(_PENDING_SPECS, _PENDING_STATES),
                daemon=True,
                name="provider-bootstrap",
            )
            bootstrap_thread.start()
            print(
                f"Installing dependencies for {len(_PENDING_SPECS)} provider(s) "
                "in the background; tools return a retry directive until ready."
            )
        if _warm_remote_enabled():
            warm_thread = threading.Thread(
                target=_warm_remote_providers,
                args=(bootstrap_thread if _PENDING_SPECS else None,),
                daemon=True,
                name="remote-warmup",
            )
            warm_thread.start()
            if _refresh_remote_enabled():
                threading.Thread(
                    target=_refresh_remote_providers_forever,
                    daemon=True,
                    name="remote-refresh",
                ).start()
            rest_warm_thread = threading.Thread(
                target=_warm_rest_providers, daemon=True, name="rest-warmup"
            )
            rest_warm_thread.start()
            oauth_warm_thread = threading.Thread(
                target=_warm_oauth_providers, daemon=True, name="oauth-warmup"
            )
            oauth_warm_thread.start()
        mcp.run(transport="streamable-http", host=MCP_HOST, port=MCP_PORT)
    except Exception as exc:
        print(f"main error: {exc}")
        traceback.print_exc()
        raise
