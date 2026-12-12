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


def test_endpoint_uses_reloader(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from frontend.app import create_app

    client = TestClient(create_app(config_dir=tmp_path, env_file=tmp_path / "e"))
    monkeypatch.setattr(tool_registry, "reloader", lambda: {"added": ["x"]}, raising=False)
    body = client.post("/api/restart").json()
    assert body["ok"] is True and body["mode"] == "reload" and body["added"] == ["x"]
