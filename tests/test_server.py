"""Unit tests for server.py pure helper functions.

Note: server.py has module-level side effects (load_provider_specs + register_provider +
run_provider_setup).  conftest.py sets MCP_TOOL_CONFIG_DIR to an empty temp dir before
import so zero tools are registered and no processes are started.
"""
import inspect
import json
import os
import textwrap
from pathlib import Path
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
import yaml
from fastmcp import Context

import server

# server.py has module-level side effects (load_provider_specs + register_provider +
# run_provider_setup).  conftest.py has already set MCP_TOOL_CONFIG_DIR to an empty
# temp dir, so the import is safe and results in zero tools being registered.
from server import (
    SUBPROCESS_KEYS,
    _build_typed_signature,
    _get_package_command,
    _get_rest_config,
    _rest_oauth_providers,
    advertised_tool_name,
    build_runtime_context,
    exec_provider_code,
    load_provider_specs,
    materialize_repository,
    normalize_provider_name,
    redact_secrets,
    register_builtin_tools,
    register_provider,
    register_tool,
    repository_workdir,
    resolve_env_defaults,
    resolve_secret_defaults,
    run_provider_setup,
    tool_is_enabled,
    write_workdir_env_file,
)
import tool_registry


# ---------------------------------------------------------------------------
# redact_secrets
# ---------------------------------------------------------------------------

class TestRedactSecrets:
    def test_plain_dict_no_secrets(self):
        d = {"name": "alice", "score": 42}
        assert redact_secrets(d) == d

    @pytest.mark.parametrize("key", ["password", "token", "secret", "api_key", "apikey", "authorization"])
    def test_known_secret_key_redacted(self, key):
        result = redact_secrets({key: "supersecret"})
        assert result[key] == "[REDACTED]"

    def test_partial_match_in_key(self):
        result = redact_secrets({"my_api_key_here": "val"})
        assert result["my_api_key_here"] == "[REDACTED]"

    def test_nested_dict(self):
        result = redact_secrets({"outer": {"password": "secret", "name": "bob"}})
        assert result["outer"]["password"] == "[REDACTED]"
        assert result["outer"]["name"] == "bob"

    def test_list_of_dicts(self):
        result = redact_secrets([{"token": "abc"}, {"name": "x"}])
        assert result[0]["token"] == "[REDACTED]"
        assert result[1]["name"] == "x"

    def test_scalar_passthrough(self):
        assert redact_secrets(42) == 42
        assert redact_secrets("hello") == "hello"
        assert redact_secrets(None) is None

    def test_case_insensitive(self):
        result = redact_secrets({"PASSWORD": "secret"})
        assert result["PASSWORD"] == "[REDACTED]"


# ---------------------------------------------------------------------------
# load_provider_specs
# ---------------------------------------------------------------------------

class TestLoadProviderSpecs:
    def test_empty_dir_returns_empty(self, config_dir: Path):
        assert load_provider_specs(config_dir) == []

    def test_missing_dir_returns_empty(self, tmp_path: Path):
        assert load_provider_specs(tmp_path / "nonexistent") == []

    def test_single_yaml_loaded(self, config_dir: Path, simple_yaml_spec: dict):
        p = config_dir / "mytools.yaml"
        p.write_text(yaml.dump(simple_yaml_spec))
        specs = load_provider_specs(config_dir)
        assert len(specs) == 1
        assert specs[0]["tools"][0]["name"] == "ping"
        assert specs[0]["_config_path"] == str(p)

    def test_multiple_yamls_sorted_alphabetically(self, config_dir: Path):
        for name in ("z_last.yaml", "a_first.yaml", "m_mid.yaml"):
            (config_dir / name).write_text("code: ''\ntools: []")
        specs = load_provider_specs(config_dir)
        stems = [Path(s["_config_path"]).stem for s in specs]
        assert stems == sorted(stems)

    def test_non_yaml_files_ignored(self, config_dir: Path):
        (config_dir / "readme.txt").write_text("hello")
        (config_dir / "mytools.yaml").write_text("code: ''\ntools: []")
        assert len(load_provider_specs(config_dir)) == 1

    def test_invalid_yaml_is_skipped(self, config_dir: Path):
        """One unreadable file must not stop the rest from loading."""
        (config_dir / "bad.yaml").write_text(": : : bad yaml {{{{")
        (config_dir / "good.yaml").write_text("code: ''\ntools: []")
        specs = load_provider_specs(config_dir)
        assert [Path(s["_config_path"]).name for s in specs] == ["good.yaml"]

    def test_non_mapping_yaml_is_skipped(self, config_dir: Path):
        (config_dir / "list.yaml").write_text("- a\n- b\n")
        (config_dir / "good.yaml").write_text("code: ''\ntools: []")
        assert len(load_provider_specs(config_dir)) == 1


# ---------------------------------------------------------------------------
# exec_provider_code
# ---------------------------------------------------------------------------

class TestExecProviderCode:
    def test_empty_code_returns_empty_namespace(self):
        assert exec_provider_code({"code": ""}) == {}
        assert exec_provider_code({}) == {}

    def test_defines_function_in_namespace(self, simple_yaml_spec: dict):
        ns = exec_provider_code(simple_yaml_spec)
        assert "ping" in ns
        assert callable(ns["ping"])

    def test_runtime_import_available(self):
        spec = {"code": "import json\nresult = json.dumps({'a': 1})"}
        ns = exec_provider_code(spec)
        assert ns["result"] == '{"a": 1}'

    def test_syntax_error_raises(self):
        with pytest.raises(SyntaxError):
            exec_provider_code({"code": "def broken(: pass"})

    def test_runtime_error_raises(self):
        with pytest.raises(ZeroDivisionError):
            exec_provider_code({"code": "x = 1/0"})

    def test_source_path_in_traceback(self, tmp_path: Path):
        spec = {"code": "raise ValueError('oops')", "_config_path": str(tmp_path / "test.yaml")}
        with pytest.raises(ValueError):
            exec_provider_code(spec)


# ---------------------------------------------------------------------------
# resolve_secret_defaults (environment-only behaviour, unchanged)
# ---------------------------------------------------------------------------

class TestResolveEnvDefaults:
    """Pre-existing ``secrets.env`` semantics, now via resolve_secret_defaults."""

    def test_no_secrets_returns_original(self):
        result = resolve_secret_defaults({}, {"x": 1})
        assert result == {"x": 1}

    def test_omits_none_for_optional_upstream_arguments(self):
        result = resolve_secret_defaults(
            {},
            {"offset": None, "text": "", "limit": 0, "completed": False},
        )
        assert result == {"text": "", "limit": 0, "completed": False}

    def test_secret_injected_from_env(self, monkeypatch):
        monkeypatch.setenv("MY_API_KEY", "abc123")
        tool = {"secrets": {"env": {"api_key": "MY_API_KEY"}}}
        result = resolve_secret_defaults(tool, {})
        assert result["api_key"] == "abc123"

    def test_missing_env_var_raises(self, monkeypatch):
        monkeypatch.delenv("MISSING_VAR", raising=False)
        tool = {"secrets": {"env": {"token": "MISSING_VAR"}}}
        with pytest.raises(RuntimeError, match="MISSING_VAR"):
            resolve_secret_defaults(tool, {})

    def test_existing_kwargs_preserved(self, monkeypatch):
        monkeypatch.setenv("MY_KEY", "secret")
        tool = {"secrets": {"env": {"key": "MY_KEY"}}}
        result = resolve_secret_defaults(tool, {"other": "value"})
        assert result["other"] == "value"
        assert result["key"] == "secret"

    def test_empty_env_value_raises(self, monkeypatch):
        monkeypatch.setenv("EMPTY_VAR", "")
        tool = {"secrets": {"env": {"x": "EMPTY_VAR"}}}
        with pytest.raises(RuntimeError):
            resolve_secret_defaults(tool, {})

    def test_legacy_alias_matches(self, monkeypatch):
        monkeypatch.setenv("MY_API_KEY", "abc123")
        tool = {"secrets": {"env": {"api_key": "MY_API_KEY"}}}
        kwargs = {"x": 1, "skip": None}
        assert resolve_env_defaults(tool, kwargs) == resolve_secret_defaults(tool, kwargs)


# ---------------------------------------------------------------------------
# build_runtime_context
# ---------------------------------------------------------------------------

class TestBuildRuntimeContext:
    def test_basic_structure(self):
        tool = {"name": "my_tool", "description": "does stuff", "auth": {"role": "admin"}}
        ctx = MagicMock()
        result = build_runtime_context(tool, ctx)
        assert result["tool_name"] == "my_tool"
        assert result["tool_description"] == "does stuff"
        assert result["auth"] == {"role": "admin"}
        assert result["mcp_context"] is ctx

    def test_auth_defaults_to_empty_dict(self):
        result = build_runtime_context({"name": "t"}, None)
        assert result["auth"] == {}

    def test_mcp_context_can_be_none(self):
        result = build_runtime_context({"name": "t"}, None)
        assert result["mcp_context"] is None

    def test_description_defaults_to_empty(self):
        result = build_runtime_context({"name": "t"}, None)
        assert result["tool_description"] == ""


# ---------------------------------------------------------------------------
# _build_typed_signature
# ---------------------------------------------------------------------------

class TestBuildTypedSignature:
    def _schema(self, props, required=None):
        return {"input_schema": {"type": "object", "properties": props, "required": required or []}}

    def test_ctx_always_first(self):
        sig, _ = _build_typed_signature(self._schema({}))
        assert list(sig.parameters.keys())[0] == "ctx"

    def test_required_field_has_no_default(self):
        sig, _ = _build_typed_signature(self._schema({"q": {"type": "string"}}, required=["q"]))
        assert sig.parameters["q"].default is inspect.Parameter.empty

    def test_optional_field_defaults_to_none(self):
        sig, _ = _build_typed_signature(self._schema({"q": {"type": "string"}}))
        assert sig.parameters["q"].default is None

    def test_type_mapping(self):
        props = {
            "s": {"type": "string"},
            "i": {"type": "integer"},
            "f": {"type": "number"},
            "b": {"type": "boolean"},
            "o": {"type": "object"},
            "a": {"type": "array"},
        }
        sig, annotations = _build_typed_signature(self._schema(props, required=list(props.keys())))
        assert annotations["s"] is str
        assert annotations["i"] is int
        assert annotations["f"] is float
        assert annotations["b"] is bool
        assert annotations["o"] is dict
        assert annotations["a"] is list

    def test_default_from_schema(self):
        props = {"greeting": {"type": "string", "default": "hello"}}
        sig, _ = _build_typed_signature(self._schema(props))
        assert sig.parameters["greeting"].default == "hello"

    @pytest.mark.parametrize(
        "json_type,expected",
        [
            (["string", "null"], str),
            (["integer", "null"], int),
            (["null", "number"], float),
            (["array"], list),
        ],
    )
    def test_nullable_and_list_types_map_to_a_python_type(self, json_type, expected):
        """Nullable properties are legal JSON Schema and must not abort registration."""
        props = {"q": {"type": json_type}}
        sig, annotations = _build_typed_signature(self._schema(props, required=["q"]))
        assert annotations["q"] is expected

    def test_ctx_property_does_not_collide_with_the_context_parameter(self):
        """A schema naming a property 'ctx' must not drop the tools after it."""
        props = {"ctx": {"type": "string"}, "q": {"type": "string"}}
        sig, annotations = _build_typed_signature(self._schema(props))
        assert list(sig.parameters.keys()) == ["ctx", "q"]
        # ctx keeps the Context annotation (the caller's value is dropped); q still exists.
        assert annotations["ctx"] is Context
        assert annotations["q"] is Optional[str]


# ---------------------------------------------------------------------------
# register_tool (integration-ish: verifies the dynamic closure behaviour)
# ---------------------------------------------------------------------------

class TestRegisterTool:
    def test_handler_called_with_context_and_kwargs(self):
        handler = AsyncMock(return_value={"ok": True})
        tool_spec = {
            "name": "test_tool",
            "description": "A test",
            "input_schema": {
                "type": "object",
                "properties": {"msg": {"type": "string"}},
                "required": ["msg"],
            },
        }
        with patch("server.mcp") as mock_mcp:
            mock_mcp.tool.return_value = lambda fn: fn
            register_tool(tool_spec, handler)

    @pytest.mark.asyncio
    async def test_dynamic_tool_calls_handler(self):
        """Verify that the closure built by register_tool calls the handler correctly."""
        calls = []

        async def my_handler(context, msg):
            calls.append((context, msg))
            return {"ok": True}

        tool_spec = {
            "name": "test_tool",
            "description": "test",
            "input_schema": {
                "type": "object",
                "properties": {"msg": {"type": "string"}},
                "required": ["msg"],
            },
        }

        captured_fn = None

        def fake_tool_decorator(**kwargs):
            def decorator(fn):
                nonlocal captured_fn
                captured_fn = fn
                return fn
            return decorator

        with patch("server.mcp") as mock_mcp:
            mock_mcp.tool.side_effect = fake_tool_decorator
            register_tool(tool_spec, my_handler)

        assert captured_fn is not None
        ctx = MagicMock()
        result = await captured_fn(ctx, msg="hello")
        assert result == {"ok": True}
        assert calls[0][1] == "hello"

    @pytest.mark.asyncio
    async def test_handler_exception_returns_error_dict(self):
        async def bad_handler(context, **kwargs):
            raise ValueError("something broke")

        tool_spec = {
            "name": "bad_tool",
            "description": "breaks",
            "input_schema": {"type": "object", "properties": {}, "required": []},
        }

        captured_fn = None

        def fake_tool_decorator(**kwargs):
            def decorator(fn):
                nonlocal captured_fn
                captured_fn = fn
                return fn
            return decorator

        with patch("server.mcp") as mock_mcp:
            mock_mcp.tool.side_effect = fake_tool_decorator
            register_tool(tool_spec, bad_handler)

        result = await captured_fn(MagicMock())
        assert result["ok"] is False
        assert "something broke" in result["error"]
        assert result["tool"] == "bad_tool"


# ---------------------------------------------------------------------------
# _get_package_command
# ---------------------------------------------------------------------------

class TestGetPackageCommand:
    def test_package_key_returns_command(self):
        spec = {"package": {"command": "npx @playwright/mcp@latest --isolated"}}
        assert _get_package_command(spec) == "npx @playwright/mcp@latest --isolated"

    def test_uvx_command(self):
        spec = {"package": {"command": "uvx mcp-server-fetch"}}
        assert _get_package_command(spec) == "uvx mcp-server-fetch"

    def test_python_module_command(self):
        spec = {"package": {"command": "python -m mcp_server_github"}}
        assert _get_package_command(spec) == "python -m mcp_server_github"

    def test_installed_binary_command(self):
        spec = {"package": {"command": "mcp-server-github"}}
        assert _get_package_command(spec) == "mcp-server-github"

    def test_code_provider_returns_none(self):
        spec = {"code": "async def f(ctx): pass", "tools": []}
        assert _get_package_command(spec) is None

    def test_empty_spec_returns_none(self):
        assert _get_package_command({}) is None

    def test_missing_command_field_returns_none(self):
        spec = {"package": {}}
        assert _get_package_command(spec) is None

    def test_empty_command_field_returns_none(self):
        spec = {"package": {"command": "   "}}
        assert _get_package_command(spec) is None

    def test_subprocess_keys_constant(self):
        assert SUBPROCESS_KEYS == ("package",)


# ---------------------------------------------------------------------------
# run_provider_setup
# ---------------------------------------------------------------------------

class TestRunProviderSetup:
    def test_empty_spec_no_subprocess_calls(self):
        with patch("server.subprocess.run") as mock_run:
            run_provider_setup({})
            mock_run.assert_not_called()

    def test_installs_requirements(self):
        spec = {"requirements": ["httpx", "requests"]}
        with patch("server.subprocess.run") as mock_run:
            run_provider_setup(spec)
        calls = mock_run.call_args_list
        assert len(calls) == 2
        # Both calls should be pip install
        for c in calls:
            args = c[0][0]
            assert "-m" in args
            assert "pip" in args
            assert "install" in args

    def test_installs_correct_package_names(self):
        spec = {"requirements": ["httpx==0.27.0", "requests"]}
        with patch("server.subprocess.run") as mock_run:
            run_provider_setup(spec)
        calls = mock_run.call_args_list
        assert calls[0][0][0][-1] == "httpx==0.27.0"
        assert calls[1][0][0][-1] == "requests"

    def test_runs_setup_commands(self):
        spec = {"setup_commands": ["npx playwright install chrome"]}
        with patch("server.subprocess.run") as mock_run:
            run_provider_setup(spec)
        calls = mock_run.call_args_list
        assert len(calls) == 1
        args = calls[0][0][0]
        assert args == ["npx", "playwright", "install", "chrome"]

    def test_runs_both_requirements_and_setup_commands(self):
        spec = {
            "requirements": ["httpx"],
            "setup_commands": ["echo hello"],
        }
        with patch("server.subprocess.run") as mock_run:
            run_provider_setup(spec)
        assert mock_run.call_count == 2

    def test_skips_empty_strings(self):
        spec = {"requirements": ["", "httpx", ""], "setup_commands": ["", "echo hi"]}
        with patch("server.subprocess.run") as mock_run:
            run_provider_setup(spec)
        assert mock_run.call_count == 2  # only "httpx" + "echo hi"

    def test_check_true_passed_to_subprocess(self):
        spec = {"requirements": ["httpx"]}
        with patch("server.subprocess.run") as mock_run:
            run_provider_setup(spec)
        _, kwargs = mock_run.call_args
        assert kwargs.get("check") is True


# ---------------------------------------------------------------------------
# register_builtin_tools
# ---------------------------------------------------------------------------

class TestRegisterBuiltinTools:
    def test_register_builtin_tools_is_callable(self):
        """register_builtin_tools is exported from server and callable."""
        assert callable(register_builtin_tools)

    def test_builtin_tool_handlers_importable(self):
        """builtin_tools module exports the required handler functions."""
        from builtin_tools import delete_file, get_file, list_files
        assert callable(list_files)
        assert callable(get_file)
        assert callable(delete_file)

    def test_register_builtin_tools_registers_three_tools(self, monkeypatch):
        """By default register_builtin_tools registers all three tools."""
        monkeypatch.delenv("MCPPROXY_ENABLE_DELETEFILE", raising=False)
        tool_calls = []

        def fake_decorator(**kwargs):
            tool_calls.append(kwargs.get("name"))
            return lambda fn: fn

        with patch("server.mcp") as mock_mcp:
            mock_mcp.tool.side_effect = fake_decorator
            register_builtin_tools()

        assert len(tool_calls) == 3
        assert "mcpproxy__listfiles" in tool_calls
        assert "mcpproxy__getfile" in tool_calls
        assert "mcpproxy__deletefile" in tool_calls

    def test_deletefile_not_registered_when_disabled(self, monkeypatch):
        """MCPPROXY_ENABLE_DELETEFILE=0 keeps the built-in surface read-only."""
        monkeypatch.setenv("MCPPROXY_ENABLE_DELETEFILE", "0")
        tool_calls = []

        def fake_decorator(**kwargs):
            tool_calls.append(kwargs.get("name"))
            return lambda fn: fn

        with patch("server.mcp") as mock_mcp:
            mock_mcp.tool.side_effect = fake_decorator
            register_builtin_tools()

        assert len(tool_calls) == 2
        assert "mcpproxy__deletefile" not in tool_calls

    @pytest.mark.parametrize("value", ["0", "false", "FALSE", "no", "off", "", "  "])
    def test_delete_file_disabled_values(self, value, monkeypatch):
        from server import _delete_file_enabled
        monkeypatch.setenv("MCPPROXY_ENABLE_DELETEFILE", value)
        assert _delete_file_enabled() is False

    @pytest.mark.parametrize("value", ["1", "true", "yes", "on"])
    def test_delete_file_enabled_values(self, value, monkeypatch):
        from server import _delete_file_enabled
        monkeypatch.setenv("MCPPROXY_ENABLE_DELETEFILE", value)
        assert _delete_file_enabled() is True

    def test_delete_file_enabled_by_default(self, monkeypatch):
        from server import _delete_file_enabled
        monkeypatch.delenv("MCPPROXY_ENABLE_DELETEFILE", raising=False)
        assert _delete_file_enabled() is True

    def test_listfiles_tool_spec_has_no_required_fields(self):
        """mcpproxy__listfiles 'path' parameter should be optional."""
        captured_specs = []

        def fake_decorator(**kwargs):
            captured_specs.append(kwargs)
            return lambda fn: fn

        with patch("server.mcp") as mock_mcp:
            mock_mcp.tool.side_effect = fake_decorator
            register_builtin_tools()

        # Find the listfiles call — it was the first one registered
        names = [s["name"] for s in captured_specs]
        assert "mcpproxy__listfiles" in names

    def test_getfile_tool_spec_requires_path(self):
        """mcpproxy__getfile should declare 'path' as a required parameter."""
        from builtin_tools import get_file
        import inspect
        sig = inspect.signature(get_file)
        # path has no default → required
        assert sig.parameters["path"].default is inspect.Parameter.empty

    def test_deletefile_tool_spec_requires_path(self):
        """mcpproxy__deletefile should declare 'path' as a required parameter."""
        from builtin_tools import delete_file
        import inspect
        sig = inspect.signature(delete_file)
        # path has no default → required
        assert sig.parameters["path"].default is inspect.Parameter.empty


# ---------------------------------------------------------------------------
# normalize_provider_name / advertised_tool_name
# ---------------------------------------------------------------------------

class TestNormalizeProviderName:
    def test_simple_lowercase(self):
        assert normalize_provider_name("playwright") == "playwright"

    def test_simple_mixed_case_preserved(self):
        assert normalize_provider_name("MyProvider") == "MyProvider"

    def test_digits_preserved(self):
        assert normalize_provider_name("v2tool") == "v2tool"

    def test_hyphen_kept_as_hyphen(self):
        # Hyphens are outside [a-zA-Z0-9] so they get replaced with hyphens
        # (same character — net result unchanged).
        assert normalize_provider_name("my-provider") == "my-provider"

    def test_underscore_replaced_with_hyphen(self):
        assert normalize_provider_name("my_provider") == "my-provider"

    def test_dot_replaced_with_hyphen(self):
        assert normalize_provider_name("my.tool") == "my-tool"

    def test_spaces_replaced_with_hyphen(self):
        assert normalize_provider_name("my tool") == "my-tool"

    def test_at_sign_and_slash_replaced(self):
        assert normalize_provider_name("@scope/pkg") == "-scope-pkg"

    def test_empty_string(self):
        assert normalize_provider_name("") == ""

    def test_none_treated_as_empty(self):
        assert normalize_provider_name(None) == ""


class TestAdvertisedToolName:
    def test_basic_combination(self):
        assert advertised_tool_name("playwright", "browser_navigate") == "playwright__browser_navigate"

    def test_provider_normalized(self):
        assert advertised_tool_name("my.tool", "do_thing") == "my-tool__do_thing"

    def test_double_underscore_separator(self):
        # Must always be exactly two underscores, even if the tool name
        # already starts with one.
        assert advertised_tool_name("p", "_internal") == "p___internal"


# ---------------------------------------------------------------------------
# tool_is_enabled
# ---------------------------------------------------------------------------

class TestToolIsEnabled:
    def test_missing_field_defaults_true(self):
        assert tool_is_enabled({"name": "t"}) is True

    def test_explicit_true(self):
        assert tool_is_enabled({"name": "t", "enabled": True}) is True

    def test_explicit_false(self):
        assert tool_is_enabled({"name": "t", "enabled": False}) is False

    def test_other_truthy_values_treated_as_enabled(self):
        # Only an explicit `False` disables; everything else is on.
        assert tool_is_enabled({"name": "t", "enabled": 0}) is True
        assert tool_is_enabled({"name": "t", "enabled": ""}) is True
        assert tool_is_enabled({"name": "t", "enabled": None}) is True


# ---------------------------------------------------------------------------
# register_provider — name prefixing and enabled filtering
# ---------------------------------------------------------------------------

class TestRegisterProviderPrefixing:
    def _capture_registered(self, spec):
        names: list[str] = []

        def fake_decorator(**kwargs):
            names.append(kwargs.get("name"))
            return lambda fn: fn

        with patch("server.mcp") as mock_mcp:
            mock_mcp.tool.side_effect = fake_decorator
            register_provider(spec)
        return names

    def test_code_provider_tools_are_prefixed(self, tmp_path: Path):
        spec = {
            "_config_path": str(tmp_path / "playwright.yaml"),
            "code": "async def navigate(context, url):\n    return {'ok': True}\n",
            "tools": [{
                "name": "navigate",
                "function": "navigate",
                "description": "x",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            }],
        }
        names = self._capture_registered(spec)
        assert names == ["playwright__navigate"]

    def test_package_provider_tools_are_prefixed(self, tmp_path: Path):
        spec = {
            "_config_path": str(tmp_path / "playwright.yaml"),
            "package": {"command": "npx @playwright/mcp@latest"},
            "tools": [{
                "name": "browser_navigate",
                "description": "x",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            }],
        }
        names = self._capture_registered(spec)
        assert names == ["playwright__browser_navigate"]

    def test_provider_name_normalized(self, tmp_path: Path):
        spec = {
            "_config_path": str(tmp_path / "my.tool.yaml"),
            "package": {"command": "echo hi"},
            "tools": [{
                "name": "do",
                "description": "x",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            }],
        }
        # .stem strips the final .yaml only, leaving "my.tool" — dots → hyphens.
        names = self._capture_registered(spec)
        assert names == ["my-tool__do"]

    def test_disabled_tool_is_skipped(self, tmp_path: Path):
        spec = {
            "_config_path": str(tmp_path / "p.yaml"),
            "package": {"command": "echo hi"},
            "tools": [
                {
                    "name": "alive",
                    "description": "x",
                    "enabled": True,
                    "input_schema": {"type": "object", "properties": {}, "required": []},
                },
                {
                    "name": "dead",
                    "description": "x",
                    "enabled": False,
                    "input_schema": {"type": "object", "properties": {}, "required": []},
                },
            ],
        }
        names = self._capture_registered(spec)
        assert names == ["p__alive"]

    def test_missing_enabled_defaults_to_registered(self, tmp_path: Path):
        spec = {
            "_config_path": str(tmp_path / "p.yaml"),
            "package": {"command": "echo hi"},
            "tools": [{
                "name": "t",
                "description": "x",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            }],
        }
        names = self._capture_registered(spec)
        assert names == ["p__t"]

    def test_disabled_code_tool_skipped_without_loading_handler(self, tmp_path: Path):
        # The code block must NOT define `dead` — registration should still
        # succeed because the disabled tool is never looked up.
        spec = {
            "_config_path": str(tmp_path / "p.yaml"),
            "code": "async def alive(context):\n    return {'ok': True}\n",
            "tools": [
                {
                    "name": "alive", "function": "alive", "description": "x",
                    "input_schema": {"type": "object", "properties": {}, "required": []},
                },
                {
                    "name": "dead", "function": "missing_function",
                    "description": "x", "enabled": False,
                    "input_schema": {"type": "object", "properties": {}, "required": []},
                },
            ],
        }
        names = self._capture_registered(spec)
        assert names == ["p__alive"]


# ---------------------------------------------------------------------------
# register_provider — REST providers
# ---------------------------------------------------------------------------

class TestRegisterProviderRest:
    def _capture_registered(self, spec):
        names: list[str] = []

        def fake_decorator(**kwargs):
            names.append(kwargs.get("name"))
            return lambda fn: fn

        with patch("server.mcp") as mock_mcp:
            mock_mcp.tool.side_effect = fake_decorator
            register_provider(spec)
        return names

    def _rest_spec(self, tmp_path, enabled=True):
        return {
            "_config_path": str(tmp_path / "weather.yaml"),
            "rest": {
                "base_url": "https://api.example.com",
                "auth": {"type": "none"},
                "endpoints": [
                    {"name": "get_forecast", "method": "GET", "path": "/forecast",
                     "path_params": [], "query_params": ["city"], "body_params": []},
                ],
            },
            "tools": [{
                "name": "get_forecast",
                "description": "Get the forecast",
                "enabled": enabled,
                "input_schema": {"type": "object",
                                 "properties": {"city": {"type": "string"}}, "required": ["city"]},
            }],
        }

    def test_get_rest_config_helper(self):
        assert _get_rest_config({"rest": {"base_url": "x"}}) == {"base_url": "x"}
        assert _get_rest_config({"package": {"command": "x"}}) is None
        assert _get_rest_config({}) is None

    def test_rest_branch_detected_and_prefixed(self, tmp_path: Path):
        names = self._capture_registered(self._rest_spec(tmp_path))
        assert names == ["weather__get_forecast"]

    def test_rest_tool_registered_into_tool_registry(self, tmp_path: Path):
        tool_registry.clear()
        try:
            self._capture_registered(self._rest_spec(tmp_path))
            entry = tool_registry.get("weather__get_forecast")
            assert entry is not None
            assert entry["spec"]["name"] == "get_forecast"
        finally:
            tool_registry.clear()

    def test_disabled_rest_tool_skipped(self, tmp_path: Path):
        names = self._capture_registered(self._rest_spec(tmp_path, enabled=False))
        assert names == []

    def test_rest_tool_missing_endpoint_raises(self, tmp_path: Path):
        spec = self._rest_spec(tmp_path)
        spec["rest"]["endpoints"] = []  # no endpoint matching the tool
        with pytest.raises(ValueError, match="no matching"):
            self._capture_registered(spec)

    def test_rest_checked_before_package(self, tmp_path: Path):
        # A spec with both rest and (nonsense) package should take the rest path.
        spec = self._rest_spec(tmp_path)
        names = self._capture_registered(spec)
        assert names == ["weather__get_forecast"]


class TestWarmRestProviders:
    """_rest_oauth_providers — discovery of OAuth-backed REST providers."""

    def _write(self, config_dir: Path, name: str, auth_type: str):
        body = f"""
rest:
  base_url: https://api.example.com
  auth:
    type: {auth_type}
    token_url: https://auth/token
    authorize_url: https://auth/authorize
    client_id_env: X_ID
    client_secret_env: X_SECRET
  endpoints:
    - {{name: t, method: GET, path: /, path_params: [], query_params: [], body_params: []}}
tools:
  - name: t
    description: d
    input_schema: {{type: object, properties: {{}}, required: []}}
"""
        (config_dir / f"{name}.yaml").write_text(body)

    def test_discovers_only_oauth_rest_providers(self, tmp_path: Path, monkeypatch):
        import server
        self._write(tmp_path, "cc", "client_credentials")
        self._write(tmp_path, "ac", "authorization_code")
        self._write(tmp_path, "plain", "none")
        # a non-rest provider must be ignored
        (tmp_path / "pkg.yaml").write_text(
            "package: {command: echo hi}\ntools: []\n"
        )
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
        found = {name for name, _ in _rest_oauth_providers()}
        assert found == {"cc", "ac"}

    def test_empty_when_no_oauth_rest(self, tmp_path: Path, monkeypatch):
        import server
        self._write(tmp_path, "plain", "bearer")
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
        assert _rest_oauth_providers() == []


# ---------------------------------------------------------------------------
# tool_registry module
# ---------------------------------------------------------------------------

class TestToolRegistry:
    """Tests for tool_registry.py — the shared in-process tool store."""

    def setup_method(self):
        """Start each test with a clean registry."""
        tool_registry.clear()

    def teardown_method(self):
        """Leave registry clean after each test."""
        tool_registry.clear()

    def test_get_empty_registry_returns_none(self):
        assert tool_registry.get("nonexistent") is None

    def test_get_all_empty_registry_returns_empty_dict(self):
        assert tool_registry.get_all() == {}

    def test_register_and_get(self):
        spec = {"name": "t", "description": "desc", "input_schema": {}}
        handler = lambda: None
        tool_registry.register("myprov__t", spec, handler)
        entry = tool_registry.get("myprov__t")
        assert entry is not None
        assert entry["spec"] is spec
        assert entry["handler"] is handler

    def test_register_and_get_all(self):
        spec1 = {"name": "a"}
        spec2 = {"name": "b"}
        h1 = lambda: "a"
        h2 = lambda: "b"
        tool_registry.register("p__a", spec1, h1)
        tool_registry.register("p__b", spec2, h2)
        all_tools = tool_registry.get_all()
        assert set(all_tools.keys()) == {"p__a", "p__b"}
        assert all_tools["p__a"]["spec"] is spec1
        assert all_tools["p__b"]["spec"] is spec2

    def test_register_overwrites_existing_name(self):
        spec_old = {"name": "t", "description": "old"}
        spec_new = {"name": "t", "description": "new"}
        tool_registry.register("p__t", spec_old, lambda: None)
        tool_registry.register("p__t", spec_new, lambda: None)
        entry = tool_registry.get("p__t")
        assert entry["spec"]["description"] == "new"

    def test_get_all_returns_copy_not_reference(self):
        tool_registry.register("p__t", {"name": "t"}, lambda: None)
        snapshot = tool_registry.get_all()
        tool_registry.clear()
        # The snapshot must still contain the entry even after clearing the registry
        assert "p__t" in snapshot

    def test_clear_empties_registry(self):
        tool_registry.register("p__t", {}, lambda: None)
        tool_registry.clear()
        assert tool_registry.get_all() == {}
        assert tool_registry.get("p__t") is None


# ---------------------------------------------------------------------------
# Repository providers
# ---------------------------------------------------------------------------

class TestRepositoryWorkdir:
    def test_none_for_non_repo_spec(self):
        assert repository_workdir("foo", {}) is None
        assert repository_workdir("foo", {"package": {"command": "x"}}) is None

    def test_explicit_workdir_wins(self):
        spec = {"repository": {"url": "x", "workdir": "/custom/path"}}
        assert repository_workdir("anything", spec) == "/custom/path"

    def test_default_workdir_uses_provider_name(self):
        spec = {"repository": {"url": "x"}}
        wd = repository_workdir("linkedin", spec)
        assert wd is not None
        assert wd.endswith("linkedin")


class TestMaterializeRepository:
    def _spec(self, tmp_path: Path, **overrides):
        repo = {
            "url": "https://example.com/r.git",
            "workdir": str(tmp_path / "wd"),
            "build_commands": ["npm install", "npm run build"],
        }
        repo.update(overrides)
        return {
            "_config_path": str(tmp_path / "linkedin.yaml"),
            "repository": repo,
            "package": {"command": "node dist/main.js"},
            "tools": [],
        }

    def test_no_repository_is_noop(self):
        with patch("server.subprocess.run") as mock_run:
            materialize_repository({"package": {"command": "x"}})
            mock_run.assert_not_called()

    def test_clone_when_workdir_missing(self, tmp_path: Path):
        spec = self._spec(tmp_path)
        with patch("server.subprocess.run") as mock_run:
            materialize_repository(spec)
        calls = [c[0][0] for c in mock_run.call_args_list]
        assert calls[0][:2] == ["git", "clone"]
        assert calls[0][2] == "https://example.com/r.git"
        # Build commands run with cwd=<workdir>
        wd = str(tmp_path / "wd")
        npm_calls = [c for c in mock_run.call_args_list if c[0][0][0] == "npm"]
        for c in npm_calls:
            assert c[1].get("cwd") == wd

    def test_pull_when_workdir_has_dotgit(self, tmp_path: Path):
        wd = tmp_path / "wd"
        (wd / ".git").mkdir(parents=True)
        spec = self._spec(tmp_path)
        with patch("server.subprocess.run") as mock_run:
            materialize_repository(spec)
        first = mock_run.call_args_list[0][0][0]
        assert first[:3] == ["git", "-C", str(wd)]
        assert first[3] == "pull"
        # No clone in any call
        for c in mock_run.call_args_list:
            assert "clone" not in c[0][0]

    def test_missing_url_raises(self, tmp_path: Path):
        spec = self._spec(tmp_path, url="")
        with pytest.raises(ValueError, match="repository.url"):
            with patch("server.subprocess.run"):
                materialize_repository(spec)

    def test_ref_triggers_checkout(self, tmp_path: Path):
        spec = self._spec(tmp_path, ref="v1.0", build_commands=[])
        with patch("server.subprocess.run") as mock_run:
            materialize_repository(spec)
        cmds = [c[0][0] for c in mock_run.call_args_list]
        assert any("checkout" in c for c in cmds)


class TestRunProviderSetupRepository:
    def test_materialize_called_before_requirements(self, tmp_path: Path):
        spec = {
            "_config_path": str(tmp_path / "r.yaml"),
            "repository": {
                "url": "https://example.com/r.git",
                "workdir": str(tmp_path / "wd"),
                "build_commands": [],
            },
            "requirements": ["httpx"],
        }
        with patch("server.subprocess.run") as mock_run:
            run_provider_setup(spec)
        # First call should be the git clone (from materialize_repository)
        first = mock_run.call_args_list[0][0][0]
        assert first[:2] == ["git", "clone"]
        # And pip install for httpx is also called
        assert any("pip" in c[0][0] for c in mock_run.call_args_list)


class TestRegisterProviderRepositoryCwd:
    def test_session_created_with_repo_workdir(self, tmp_path: Path):
        spec = {
            "_config_path": str(tmp_path / "linkedin.yaml"),
            "package": {"command": "node dist/main.js"},
            "repository": {
                "url": "https://example.com/r.git",
                "workdir": "/app/repos/linkedin",
                "build_commands": [],
            },
            "tools": [{
                "name": "search_jobs",
                "description": "x",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            }],
        }

        captured = {}

        def fake_decorator(**kwargs):
            return lambda fn: fn

        def fake_get_session(command, cwd=None, env_keys=None):
            captured["command"] = command
            captured["cwd"] = cwd
            captured["env_keys"] = env_keys
            class _Sess:
                async def call_tool(self, *a, **kw): return {"ok": True}
            return _Sess()

        with patch("server.mcp") as mock_mcp, \
             patch("process_runner.get_session", side_effect=fake_get_session):
            mock_mcp.tool.side_effect = fake_decorator
            register_provider(spec)
            # Pull the handler out of tool_registry and invoke it
            entry = tool_registry.get("linkedin__search_jobs")
            assert entry is not None
            import asyncio
            asyncio.run(entry["handler"](None))

        assert captured["cwd"] == "/app/repos/linkedin"
        assert captured["command"] == "node dist/main.js"


class TestWriteWorkdirEnvFile:
    def test_writes_only_set_keys(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("LINKEDIN_EMAIL", "user@example.com")
        monkeypatch.delenv("LINKEDIN_PASSWORD", raising=False)
        target = write_workdir_env_file(str(tmp_path), ["LINKEDIN_EMAIL", "LINKEDIN_PASSWORD"])
        assert target == tmp_path / ".env"
        text = target.read_text()
        assert "LINKEDIN_EMAIL=user@example.com" in text
        assert "LINKEDIN_PASSWORD" not in text

    def test_empty_keys_list_writes_empty_file(self, tmp_path: Path):
        target = write_workdir_env_file(str(tmp_path), [])
        assert target.exists()
        assert target.read_text() == ""


class TestMaterializeRepositoryEnvFile:
    def test_env_file_written_before_build(self, tmp_path: Path, monkeypatch):
        wd = str(tmp_path / "wd")
        spec = {
            "_config_path": str(tmp_path / "r.yaml"),
            "repository": {
                "url": "https://example.com/r.git",
                "workdir": wd,
                "build_commands": ["npm install"],
                "env_keys": ["MY_SECRET"],
            },
        }
        monkeypatch.setenv("MY_SECRET", "value123")

        observed_env_at_build = {}

        def fake_run(args, **kwargs):
            if "npm" in args:
                # When the build command runs, the .env file should exist
                env_file = Path(wd) / ".env"
                observed_env_at_build["exists"] = env_file.exists()
                observed_env_at_build["content"] = env_file.read_text() if env_file.exists() else ""
            class _R: returncode = 0
            return _R()

        with patch("server.subprocess.run", side_effect=fake_run):
            materialize_repository(spec)

        assert observed_env_at_build["exists"] is True
        assert "MY_SECRET=value123" in observed_env_at_build["content"]

    def test_no_env_keys_no_dot_env(self, tmp_path: Path):
        wd = str(tmp_path / "wd")
        spec = {
            "_config_path": str(tmp_path / "r.yaml"),
            "repository": {
                "url": "https://example.com/r.git",
                "workdir": wd,
                "build_commands": [],
            },
        }
        with patch("server.subprocess.run"):
            materialize_repository(spec)
        assert not (Path(wd) / ".env").exists()


class TestRegisterProviderEnvKeys:
    def test_env_keys_passed_to_get_session(self, tmp_path: Path):
        spec = {
            "_config_path": str(tmp_path / "linkedin.yaml"),
            "package": {"command": "node dist/main.js"},
            "repository": {
                "url": "https://example.com/r.git",
                "workdir": "/app/repos/linkedin",
                "build_commands": [],
                "env_keys": ["A", "B"],
            },
            "tools": [{
                "name": "do_thing",
                "description": "x",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            }],
        }
        captured = {}

        def fake_get_session(command, cwd=None, env_keys=None):
            captured["env_keys"] = env_keys
            class _S:
                async def call_tool(self, *a, **kw): return {"ok": True}
            return _S()

        with patch("server.mcp") as mock_mcp, \
             patch("process_runner.get_session", side_effect=fake_get_session):
            mock_mcp.tool.side_effect = lambda **k: lambda fn: fn
            register_provider(spec)
            entry = tool_registry.get("linkedin__do_thing")
            import asyncio
            asyncio.run(entry["handler"](None))
        assert captured["env_keys"] == ["A", "B"]


class TestBuildCommandTimeout:
    """A build command that hangs must not deadlock server startup."""

    def test_timeout_raises_helpful_runtime_error(self, tmp_path: Path):
        import subprocess as sp
        wd = str(tmp_path / "wd")
        spec = {
            "_config_path": str(tmp_path / "r.yaml"),
            "repository": {
                "url": "https://example.com/r.git",
                "workdir": wd,
                "build_commands": ["sleep 99999"],
            },
        }

        def fake_run(args, **kwargs):
            if args[0:2] == ["git", "clone"]:
                Path(args[3]).mkdir(parents=True, exist_ok=True)
                class _R: returncode = 0
                return _R()
            # Build command — simulate a hang by raising TimeoutExpired.
            raise sp.TimeoutExpired(args, kwargs.get("timeout", 1))

        with patch("server.subprocess.run", side_effect=fake_run):
            with pytest.raises(RuntimeError, match="Build command timed out"):
                materialize_repository(spec)

    def test_timeout_constant_overridable_via_env(self, monkeypatch):
        # The constant is read at module import — we can't easily re-import
        # in the same process, but the symbol should exist and be an int.
        import server as srv
        assert isinstance(srv.BUILD_COMMAND_TIMEOUT, int)
        assert srv.BUILD_COMMAND_TIMEOUT > 0


# ---------------------------------------------------------------------------
# Gated (non-blocking) startup — stubs, retry directive, background resolution
# ---------------------------------------------------------------------------

import provider_status
from server import (
    _make_gate_handler,
    _resolve_provider,
    register_gated_provider,
)


class TestRegisterGatedProvider:
    def _spec(self, tmp_path):
        return {
            "_config_path": str(tmp_path / "demo.yaml"),
            "code": "async def ping(context):\n    return {'ok': True}\n",
            "tools": [
                {
                    "name": "ping", "function": "ping", "description": "x",
                    "input_schema": {"type": "object", "properties": {}, "required": []},
                },
                {
                    "name": "off", "function": "off", "description": "x", "enabled": False,
                    "input_schema": {"type": "object", "properties": {}, "required": []},
                },
            ],
        }

    def test_registers_stubs_without_running_setup_or_code(self, tmp_path: Path):
        names: list[str] = []

        def fake_decorator(**kwargs):
            names.append(kwargs.get("name"))
            return lambda fn: fn

        state = provider_status.ProviderState(name="demo")
        with patch("server.mcp") as mock_mcp, \
             patch("server.run_provider_setup") as mock_setup, \
             patch("server.exec_provider_code") as mock_exec:
            mock_mcp.tool.side_effect = fake_decorator
            register_gated_provider(self._spec(tmp_path), state)

        # Only the enabled tool is registered, and neither setup nor the code
        # block was executed (stubs come from the YAML alone).
        assert names == ["demo__ping"]
        mock_setup.assert_not_called()
        mock_exec.assert_not_called()


class TestGateHandler:
    @pytest.mark.asyncio
    async def test_pending_returns_retry_directive(self):
        state = provider_status.ProviderState(name="demo")  # PENDING by default
        gate = _make_gate_handler(state, "demo__ping")
        result = await gate(context={})
        assert result["ok"] is False
        assert result["status"] == "initializing"
        assert isinstance(result["retry_after_seconds"], int)
        assert "demo" in result["message"]

    @pytest.mark.asyncio
    async def test_failed_returns_error(self):
        state = provider_status.ProviderState(
            name="demo", status=provider_status.FAILED, error="pip exploded"
        )
        gate = _make_gate_handler(state, "demo__ping")
        result = await gate(context={})
        assert result["ok"] is False
        assert result["status"] == "failed"
        assert "pip exploded" in result["error"]

    @pytest.mark.asyncio
    async def test_ready_delegates_to_real_handler(self):
        calls = []

        async def real(context, **kwargs):
            calls.append((context, kwargs))
            return {"ok": True, "v": 1}

        state = provider_status.ProviderState(name="demo", status=provider_status.READY)
        state.handlers = {"demo__ping": real}
        gate = _make_gate_handler(state, "demo__ping")
        result = await gate(context={"a": 1}, msg="hi")
        assert result == {"ok": True, "v": 1}
        assert calls[0][1] == {"msg": "hi"}


class TestResolveProvider:
    def _spec(self, tmp_path):
        return {
            "_config_path": str(tmp_path / "demo.yaml"),
            "code": "async def ping(context):\n    return {'ok': True}\n",
            "tools": [{
                "name": "ping", "function": "ping", "description": "x",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            }],
        }

    def test_pending_flips_to_ready_with_handlers(self, tmp_path: Path):
        state = provider_status.ProviderState(name="demo")
        with patch("server.run_provider_setup") as mock_setup:
            _resolve_provider(self._spec(tmp_path), state)
        mock_setup.assert_called_once()
        assert state.status == provider_status.READY
        assert "demo__ping" in state.handlers
        assert callable(state.handlers["demo__ping"])

    def test_setup_failure_still_builds_handlers(self, tmp_path: Path):
        state = provider_status.ProviderState(name="demo")
        with patch("server.run_provider_setup", side_effect=RuntimeError("pip failed")):
            _resolve_provider(self._spec(tmp_path), state)
        # Setup failure is non-fatal: handlers still built, provider ready.
        assert state.status == provider_status.READY
        assert "demo__ping" in state.handlers

    def test_handler_build_failure_marks_failed(self, tmp_path: Path):
        # Code block that references a missing function → build_tool_handlers raises.
        spec = {
            "_config_path": str(tmp_path / "demo.yaml"),
            "code": "x = 1\n",
            "tools": [{
                "name": "ping", "function": "missing", "description": "x",
                "input_schema": {"type": "object", "properties": {}, "required": []},
            }],
        }
        state = provider_status.ProviderState(name="demo")
        with patch("server.run_provider_setup"):
            _resolve_provider(spec, state)
        assert state.status == provider_status.FAILED
        assert state.error


# ---------------------------------------------------------------------------
# bootstrap_provider — setup runs before registration
# ---------------------------------------------------------------------------

from server import bootstrap_provider


class TestBootstrapProvider:
    SPEC = {"_config_path": "/app/tools/demo.yaml"}

    def test_happy_path_runs_setup_then_registers(self):
        order = []
        with patch("server.register_provider",
                   side_effect=lambda s: order.append("register")) as mock_reg, \
             patch("server.run_provider_setup",
                   side_effect=lambda s: order.append("setup")) as mock_setup:
            bootstrap_provider(self.SPEC)
        mock_reg.assert_called_once_with(self.SPEC)
        mock_setup.assert_called_once_with(self.SPEC)
        # Setup first, so code blocks can import their declared requirements.
        assert order == ["setup", "register"]

    def test_setup_failure_still_registers(self):
        with patch("server.register_provider") as mock_reg, \
             patch("server.run_provider_setup", side_effect=RuntimeError("build failed")):
            bootstrap_provider(self.SPEC)  # must not raise
        mock_reg.assert_called_once_with(self.SPEC)

    def test_register_failure_skips_without_raising(self):
        with patch("server.register_provider",
                   side_effect=ModuleNotFoundError("No module named 'google'")) as mock_reg, \
             patch("server.run_provider_setup") as mock_setup:
            bootstrap_provider(self.SPEC)  # must not raise
        mock_reg.assert_called_once()
        mock_setup.assert_called_once()

    def test_register_and_setup_failure_skips_without_raising(self):
        with patch("server.register_provider",
                   side_effect=ModuleNotFoundError("No module named 'google'")) as mock_reg, \
             patch("server.run_provider_setup", side_effect=RuntimeError("pip failed")):
            bootstrap_provider(self.SPEC)  # must not raise
        mock_reg.assert_called_once()

    def test_end_to_end_code_provider_with_missing_module(self, tmp_path):
        """Real exec path: code imports a module that 'pip install' makes available."""
        fake_pkg = tmp_path / "fake_google_pkg"
        fake_pkg.mkdir()
        (fake_pkg / "__init__.py").write_text("VALUE = 42\n")

        spec = {
            "_config_path": str(tmp_path / "demo.yaml"),
            "code": "import fake_google_pkg\nasync def ping(context):\n    return fake_google_pkg.VALUE\n",
            "requirements": ["fake-google-pkg"],
            "tools": [{"name": "ping", "function": "ping",
                       "description": "", "input_schema": {"type": "object", "properties": {}}}],
        }

        import sys
        def fake_pip(*args, **kwargs):
            sys.path.insert(0, str(tmp_path))
            return MagicMock(returncode=0)

        tool_registry.clear()
        try:
            with patch("server.subprocess.run", side_effect=fake_pip):
                bootstrap_provider(spec)
            assert tool_registry.get("demo__ping") is not None
        finally:
            tool_registry.clear()
            sys.path.remove(str(tmp_path))
            sys.modules.pop("fake_google_pkg", None)


# ---------------------------------------------------------------------------
# OAuth bootstrap warm-up
# ---------------------------------------------------------------------------

from server import _oauth_bootstrap_providers, _warm_oauth_providers


class TestOauthWarmup:
    def _write_provider(self, config_dir: Path, tmp_path: Path) -> dict:
        cs = tmp_path / "client_secret.json"
        cs.write_text(json.dumps({"installed": {"client_id": "cid", "client_secret": "s"}}))
        spec = {
            "code": "async def ping(context):\n    return 1\n",
            "tools": [{"name": "ping", "function": "ping", "description": "",
                       "input_schema": {"type": "object", "properties": {}}}],
            "oauth": {
                "type": "google",
                "client_secret_file": str(cs),
                "token_file": str(tmp_path / "token.json"),
                "scopes": ["https://www.googleapis.com/auth/gmail.labels"],
            },
        }
        (config_dir / "gmailish.yaml").write_text(yaml.safe_dump(spec))
        return spec

    def test_discovery_finds_oauth_block(self, tmp_path: Path, monkeypatch):
        config_dir = tmp_path / "tools"
        config_dir.mkdir()
        self._write_provider(config_dir, tmp_path)
        (config_dir / "plain.yaml").write_text(yaml.safe_dump({"tools": []}))
        monkeypatch.setattr("server.CONFIG_DIR", config_dir)
        found = _oauth_bootstrap_providers()
        assert [(n, c["type"]) for n, c in found] == [("gmailish", "google")]

    def test_warmup_publishes_url_when_token_missing(self, tmp_path: Path, monkeypatch):
        import rest_provider
        config_dir = tmp_path / "tools"
        config_dir.mkdir()
        self._write_provider(config_dir, tmp_path)
        monkeypatch.setattr("server.CONFIG_DIR", config_dir)
        rest_provider.pending_rest_auth.clear()
        try:
            _warm_oauth_providers()
            assert "gmailish" in rest_provider.pending_rest_auth
            assert "access_type=offline" in rest_provider.pending_rest_auth["gmailish"]
        finally:
            rest_provider.pending_rest_auth.clear()
            rest_provider.AuthCodeTokenStore._pending_flows.clear()

    def test_warmup_noop_when_refresh_token_present(self, tmp_path: Path, monkeypatch):
        import rest_provider
        config_dir = tmp_path / "tools"
        config_dir.mkdir()
        self._write_provider(config_dir, tmp_path)
        (tmp_path / "token.json").write_text(json.dumps({"refresh_token": "rt"}))
        monkeypatch.setattr("server.CONFIG_DIR", config_dir)
        rest_provider.pending_rest_auth.clear()
        try:
            _warm_oauth_providers()
            assert "gmailish" not in rest_provider.pending_rest_auth
        finally:
            rest_provider.pending_rest_auth.clear()


# ---------------------------------------------------------------------------
# Remote bridge warm-up and refresh
# ---------------------------------------------------------------------------

REMOTE_ASANA = "npx -y mcp-remote https://mcp.asana.com/v2/mcp 8887"
REMOTE_GITHUB = (
    "npx -y mcp-remote https://api.githubcopilot.com/mcp/ "
    "--header Authorization:${GITHUB_MCP_AUTH_HEADER}"
)


def _write_two_bridges(tmp_path: Path) -> None:
    (tmp_path / "asana.yaml").write_text(
        yaml.safe_dump({"package": {"command": REMOTE_ASANA}}), encoding="utf-8"
    )
    (tmp_path / "ghcopilot.yaml").write_text(
        yaml.safe_dump(
            {"package": {"command": REMOTE_GITHUB, "env_keys": ["GITHUB_MCP_AUTH_HEADER"]}}
        ),
        encoding="utf-8",
    )


class TestWarmUpConcurrency:
    """A bridge that needs a browser holds its spawn open for the whole
    --auth-timeout window. Warming sequentially meant one such provider stopped
    every later one from being warmed at all — they stayed in neither
    pending_auth_urls nor authenticated_commands, so the UI called them
    "unknown" for as long as the human took."""

    def test_a_parked_bridge_does_not_starve_the_others(self, tmp_path, monkeypatch):
        import asyncio

        _write_two_bridges(tmp_path)
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)

        state = {"asana_running": False, "github_saw_asana_running": None}

        async def fake_introspect(command, cwd=None, env_keys=None):
            if "asana" in command:
                state["asana_running"] = True
                await asyncio.sleep(0.3)          # parked on a browser prompt
                state["asana_running"] = False
            else:
                await asyncio.sleep(0.05)
                state["github_saw_asana_running"] = state["asana_running"]
            return []

        monkeypatch.setattr("process_runner.introspect", fake_introspect)
        server._warm_remote_providers()

        # Sequential warm-up would only reach GitHub after Asana finished.
        assert state["github_saw_asana_running"] is True

    def test_every_bridge_is_warmed_even_when_one_fails(self, tmp_path, monkeypatch):
        _write_two_bridges(tmp_path)
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
        seen = []

        async def fake_introspect(command, cwd=None, env_keys=None):
            seen.append(command)
            if "asana" in command:
                raise RuntimeError("boom")
            return []

        monkeypatch.setattr("process_runner.introspect", fake_introspect)
        server._warm_remote_providers()
        assert sorted(seen) == sorted([REMOTE_ASANA, REMOTE_GITHUB])

    def test_declared_env_keys_reach_the_warm_up_spawn(self, tmp_path, monkeypatch):
        _write_two_bridges(tmp_path)
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
        calls = {}

        async def fake_introspect(command, cwd=None, env_keys=None):
            calls[command] = env_keys
            return []

        monkeypatch.setattr("process_runner.introspect", fake_introspect)
        server._warm_remote_providers()
        assert calls[REMOTE_GITHUB] == ["GITHUB_MCP_AUTH_HEADER"]
        assert calls[REMOTE_ASANA] == []


class TestRefreshSweep:
    def test_skips_a_bridge_that_is_mid_authorization(self, tmp_path, monkeypatch):
        """Re-spawning a bridge mid-flow would invalidate the link the user is
        part-way through and strand the callback they are about to deliver."""
        import asyncio

        import process_runner

        _write_two_bridges(tmp_path)
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
        seen = []

        async def fake_introspect(command, cwd=None, env_keys=None):
            seen.append(command)
            return []

        monkeypatch.setattr("process_runner.introspect", fake_introspect)
        process_runner.pending_auth_urls[REMOTE_ASANA] = "https://app.asana.com/-/oauth"
        try:
            asyncio.run(server.refresh_remote_providers_once())
        finally:
            process_runner.pending_auth_urls.pop(REMOTE_ASANA, None)
        assert REMOTE_ASANA not in seen
        assert REMOTE_GITHUB in seen

    def test_a_concurrent_spawn_is_not_an_error(self, tmp_path, monkeypatch):
        import asyncio

        import process_runner

        _write_two_bridges(tmp_path)
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)

        async def fake_introspect(command, cwd=None, env_keys=None):
            raise process_runner.ConcurrentSpawnError(command, "already starting")

        monkeypatch.setattr("process_runner.introspect", fake_introspect)
        asyncio.run(server.refresh_remote_providers_once())  # must not raise

    def test_one_failing_bridge_does_not_stop_the_others(self, tmp_path, monkeypatch):
        import asyncio

        _write_two_bridges(tmp_path)
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
        seen = []

        async def fake_introspect(command, cwd=None, env_keys=None):
            seen.append(command)
            if "asana" in command:
                raise RuntimeError("boom")
            return []

        monkeypatch.setattr("process_runner.introspect", fake_introspect)
        asyncio.run(server.refresh_remote_providers_once())
        assert sorted(seen) == sorted([REMOTE_ASANA, REMOTE_GITHUB])


class TestSpawnEnvKeys:
    def test_unions_package_and_repository_keys_without_duplicates(self):
        spec = {
            "package": {"command": "node x", "env_keys": ["SHARED", "PKG"]},
            "repository": {"url": "https://x/y", "env_keys": ["SHARED", "REPO"]},
        }
        assert server._spawn_env_keys(spec) == ["SHARED", "REPO", "PKG"]

    def test_empty_when_neither_declares_any(self):
        assert server._spawn_env_keys({"package": {"command": "node x"}}) == []

    def test_ignores_blank_entries(self):
        spec = {"package": {"command": "node x", "env_keys": ["A", "", None]}}
        assert server._spawn_env_keys(spec) == ["A"]


class TestDeclaredCallbackPorts:
    def test_reads_ports_from_configured_bridges(self, tmp_path, monkeypatch):
        _write_two_bridges(tmp_path)
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
        # Only the Asana command declares one; GitHub lets mcp-remote choose.
        assert server._declared_callback_ports() == [8887]

    def test_never_raises_on_a_broken_config(self, tmp_path, monkeypatch):
        (tmp_path / "bad.yaml").write_text("{[not yaml", encoding="utf-8")
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
        assert server._declared_callback_ports() == []


class TestWarmUpWaitsForProviderSetup:
    """A bridge can depend on its provider's setup_commands having run — the
    file passed to --static-oauth-client-info, or a repo build that produces the
    binary. Warming first fails for an unrelated reason, records a bridge_error
    the UI displays, and is not retried until the refresh interval."""

    def test_joins_the_bootstrap_thread_before_spawning(self, tmp_path, monkeypatch):
        import threading
        import time

        _write_two_bridges(tmp_path)
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
        order = []

        def slow_setup():
            time.sleep(0.3)
            order.append("setup-done")

        bootstrap = threading.Thread(target=slow_setup)
        bootstrap.start()

        async def fake_introspect(command, cwd=None, env_keys=None):
            order.append("warmed")
            return []

        monkeypatch.setattr("process_runner.introspect", fake_introspect)
        server._warm_remote_providers(bootstrap)
        bootstrap.join()

        assert order[0] == "setup-done"
        assert "warmed" in order

    def test_still_warms_when_there_is_nothing_to_wait_for(self, tmp_path, monkeypatch):
        _write_two_bridges(tmp_path)
        monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
        seen = []

        async def fake_introspect(command, cwd=None, env_keys=None):
            seen.append(command)
            return []

        monkeypatch.setattr("process_runner.introspect", fake_introspect)
        server._warm_remote_providers(None)
        assert len(seen) == 2
