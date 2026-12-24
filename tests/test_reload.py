"""POST /api/restart reloads tool YAMLs in process (no container exit)."""
import yaml

import server
import tool_registry


def _write(dirpath, name, tool, desc="d"):
    (dirpath / f"{name}.yaml").write_text(yaml.safe_dump({
        "name": name,
        "code": "def run(**kw):\n    return 1\n",
        "tools": [{"name": tool, "description": desc,
                   "input_schema": {"type": "object", "properties": {}}}],
    }))


def test_reload_adds_changes_and_removes(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(server, "_loaded_providers", {})
    monkeypatch.setattr(server, "_start_bootstrap", lambda specs, states: None)
    _write(tmp_path, "rl_a", "one")
    _write(tmp_path, "rl_b", "two")
    r = server.reload_providers()
    assert sorted(r["added"]) == ["rl_a", "rl_b"]
    assert tool_registry.get("rl-a__one") and tool_registry.get("rl-b__two")

    _write(tmp_path, "rl_a", "uno")
    (tmp_path / "rl_b.yaml").unlink()
    r = server.reload_providers()
    assert r["changed"] == ["rl_a"] and r["removed"] == ["rl_b"]
    assert tool_registry.get("rl-a__uno") and tool_registry.get("rl-a__one") is None
    assert tool_registry.get("rl-b__two") is None

    r = server.reload_providers()
    assert r["added"] == r["changed"] == r["removed"] == []


def test_an_unreadable_file_keeps_the_last_good_provider(tmp_path, monkeypatch):
    """A typo must not unload a provider that is still working."""
    monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(server, "_loaded_providers", {})
    monkeypatch.setattr(server, "_start_bootstrap", lambda specs, states: None)
    _write(tmp_path, "rl_bad", "one")
    assert server.reload_providers()["added"] == ["rl_bad"]
    spec_before = server._loaded_providers["rl_bad"][1]

    (tmp_path / "rl_bad.yaml").write_text(": : : broken {{{{", encoding="utf-8")
    r = server.reload_providers()
    assert "rl_bad" in server._loaded_providers, "a broken file unloaded a working provider"
    assert server._loaded_providers["rl_bad"][1] is spec_before
    assert "unreadable" in r["errors"]["rl_bad"]


def test_at_startup_an_unreadable_file_is_skipped_with_its_reason(tmp_path):
    errors: dict[str, str] = {}
    bad = tmp_path / "gone.yaml"
    bad.write_text(": : : broken {{{{", encoding="utf-8")
    assert server.load_provider_specs(tmp_path, errors) == []
    assert "gone" in errors and "unreadable" in errors["gone"]


def test_endpoint_uses_reloader(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from frontend.app import create_app

    client = TestClient(create_app(config_dir=tmp_path, env_file=tmp_path / "e"))
    monkeypatch.setattr(tool_registry, "reloader", lambda: {"added": ["x"]}, raising=False)
    body = client.post("/api/restart").json()
    assert body["ok"] is True and body["mode"] == "reload" and body["added"] == ["x"]


def test_concurrent_reloads_do_not_race(tmp_path, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(server, "_loaded_providers", {})
    monkeypatch.setattr(server, "_start_bootstrap", lambda specs, states: None)
    _write(tmp_path, "rl-c", "one")
    server.reload_providers()
    _write(tmp_path, "rl-c", "two")
    real = server._unload_provider

    def slow(name):
        time.sleep(0.2)
        real(name)

    monkeypatch.setattr(server, "_unload_provider", slow)
    errors = []

    def run():
        try:
            server.reload_providers()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []


def test_unload_clears_runtime_generation(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(server, "_loaded_providers", {})
    monkeypatch.setattr(server, "_start_bootstrap", lambda specs, states: None)
    _write(tmp_path, "rl-d", "one")
    server.reload_providers()
    server._runtime_generation["rl-d"] = 3
    (tmp_path / "rl-d.yaml").unlink()
    server.reload_providers()
    assert "rl-d" not in server._runtime_generation


def test_stale_bootstrap_does_not_apply(tmp_path, monkeypatch):
    import provider_status

    monkeypatch.setattr(server, "run_provider_setup", lambda spec: None)
    spec = {"_config_path": str(tmp_path / "rl-e.yaml"), "tools": []}
    old = provider_status.ProviderState(name="rl-e")
    old.stale = True
    called = []
    monkeypatch.setattr(server, "build_tool_handlers", lambda s: called.append(1) or {})
    server._resolve_provider(spec, old)
    assert called == []


def test_failed_register_is_reported_and_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(server, "_loaded_providers", {})
    monkeypatch.setattr(server, "_start_bootstrap", lambda specs, states: None)
    _write(tmp_path, "rl-f", "one")
    real = server.register_gated_provider

    def boom(spec, state):
        raise RuntimeError("boom")

    monkeypatch.setattr(server, "register_gated_provider", boom)
    r = server.reload_providers()
    assert "rl-f" in r["errors"]
    monkeypatch.setattr(server, "register_gated_provider", real)
    r = server.reload_providers()
    assert r["added"] == ["rl-f"] and r["errors"] == {}
    assert tool_registry.get("rl-f__one")
