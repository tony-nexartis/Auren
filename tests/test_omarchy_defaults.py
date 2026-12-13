"""Tests for Omarchy default agent (ACP brain) mode and settings."""

from auren import brain as b
from auren.brain import acp


def test_acp_permission_allowlist_and_denylist(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    schema = tmp_path / ".gemini/antigravity-cli/mcp/auren/system_info.json"
    schema.parent.mkdir(parents=True)
    schema.write_text("{}")

    # Allowed Auren MCP tools
    assert acp.is_permitted_acp_tool_call({"name": "mcp_auren_system_info"})
    assert acp.is_permitted_acp_tool_call({"name": "mcp__auren__open_app"})
    assert acp.is_permitted_acp_tool_call({"name": "auren__set_volume"})
    assert acp.is_permitted_acp_tool_call({"name": "call_mcp_tool", "args": {"ServerName": "auren", "ToolName": "system_info"}})
    assert acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(schema)}})

    # Denied built-in & foreign tools
    for bad in ("run_command", "bash", "shell", "write_file", "edit_file", "delete_file", "swarm", ""):
        assert not acp.is_permitted_acp_tool_call({"name": bad, "args": {"ServerName": "auren"}})
    assert not acp.is_permitted_acp_tool_call({"name": "call_mcp_tool", "args": {"ServerName": "other"}})
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(tmp_path / ".ssh/id_ed25519")}})
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(tmp_path / ".gemini/mcp/auren/../../etc/passwd.json")}})


def test_brain_omarchy_mode_follows_omarchy_default_agent(monkeypatch):
    monkeypatch.setattr(b, "omarchy_default_agent", lambda: "agy")
    monkeypatch.setattr(acp, "omarchy_default_agent", lambda: "agy")
    monkeypatch.setattr(b, "_installed", lambda cmd: cmd == "agy")
    monkeypatch.setattr(acp.shutil, "which", lambda cmd: "/usr/bin/agy" if cmd == "agy" else None)

    br = b.Brain(None, mode="omarchy")
    assert br.using_acp
    assert not br.using_backup
    assert br.active_name == "agy"


def test_brain_auto_falls_back_to_acp_when_no_claude_or_codex(monkeypatch):
    monkeypatch.setattr(b, "omarchy_default_agent", lambda: "agy")
    monkeypatch.setattr(acp, "omarchy_default_agent", lambda: "agy")
    monkeypatch.setattr(b, "_installed", lambda cmd: cmd == "agy")
    monkeypatch.setattr(acp.shutil, "which", lambda cmd: "/usr/bin/agy" if cmd == "agy" else None)

    br = b.Brain(None, mode="auto")
    assert br.using_acp
    assert br.active_name == "agy"


def test_omarchy_model_defaults_to_agent_default(tmp_path, monkeypatch):
    import pytest

    from auren import settings

    monkeypatch.setattr(settings, "CONFIG_FILE", tmp_path / "config.toml")
    monkeypatch.setattr(settings, "LEGACY", tmp_path / "settings.json")

    assert acp.DEFAULT_AGY_MODEL == ""
    assert acp.AcpBrain(None).model == ""
    assert b.Brain(None).acp.model == ""
    assert settings.load()["brain.omarchy_model"] == ""
    assert settings.set_value("brain.omarchy_model", "custom-model") == "custom-model"
    assert settings.set_value("brain.omarchy_model", "") == ""
    with pytest.raises(ValueError):
        settings.set_value("brain.omarchy_model", "bad; rm -rf")
