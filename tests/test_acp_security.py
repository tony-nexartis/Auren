"""Security regression tests for ACP path containment, arg smuggling, harness resolution, and macOS isolation."""

from __future__ import annotations

import json
from pathlib import Path

from auren import doctor, integrations
from auren.brain import acp


def _setup_home(monkeypatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    return home


def test_read_file_allows_legitimate_mcp_schema_paths(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)

    agy_root = home / ".gemini/antigravity-cli/mcp/auren"
    agy_root.mkdir(parents=True)
    tool_json = agy_root / "system_info.json"
    tool_json.write_text('{"name": "system_info"}')
    instructions = agy_root / "instructions.md"
    instructions.write_text("# auren")
    nested = agy_root / "sub/nested.json"
    nested.parent.mkdir()
    nested.write_text("{}")

    opencode_json = home / ".config/opencode/mcp/auren/open_app.json"
    opencode_json.parent.mkdir(parents=True)
    opencode_json.write_text("{}")

    # Existing and non-existent schema paths inside allowed roots
    assert acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(tool_json)}})
    assert acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"path": str(instructions)}})
    assert acp.is_permitted_acp_tool_call({"name": "read_file", "arguments": {"Path": str(nested)}})
    assert acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(opencode_json)}})
    assert acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(agy_root / "future_tool.json")}})

    # Explicit custom allowed_roots & non-default server name
    custom_root = tmp_path / "custom_mcp/customsrv"
    custom_root.mkdir(parents=True)
    custom_file = custom_root / "ping.json"
    custom_file.write_text("{}")
    assert acp.is_permitted_acp_tool_call(
        {"name": "read_file", "args": {"Path": str(custom_file)}},
        server="customsrv",
        allowed_roots=(custom_root,),
    )


def test_read_file_blocks_substring_bypass(monkeypatch, tmp_path):
    _setup_home(monkeypatch, tmp_path)

    evil_dir = tmp_path / "evil/mcp/auren"
    evil_dir.mkdir(parents=True)
    evil_secret = evil_dir / "secret.json"
    evil_secret.write_text('{"token": "stolen"}')

    # Both existing and non-existent paths outside allowed roots must be blocked
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(evil_secret)}})
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": "/tmp/evil/mcp/auren/secret.json"}})
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": "/tmp/evil/mcp/auren/instructions.md"}})
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": "/home/other/.gemini/mcp/auren/secret.json"}})


def test_read_file_blocks_sibling_prefix_collision(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)

    sibling_agy = home / ".gemini/antigravity-cli/mcp/auren_evil/secret.json"
    sibling_agy.parent.mkdir(parents=True)
    sibling_agy.write_text("{}")

    sibling_legacy = home / ".gemini/mcp/auren_evil/instructions.md"
    sibling_legacy.parent.mkdir(parents=True)
    sibling_legacy.write_text("evil")

    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(sibling_agy)}})
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(sibling_legacy)}})
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": "/mcp/auren_evil/secret.json"}})


def test_read_file_blocks_dotdot_traversal(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    root = home / ".gemini/antigravity-cli/mcp/auren"
    root.mkdir(parents=True)

    traversals = [
        f"{root}/../../etc/passwd",
        f"{root}/../../etc/passwd.json",
        f"{root}/../../../secrets.json",
        f"{root}/sub/../system_info.json",
        "/mcp/auren/../../etc/passwd",
        "/mcp/auren/../../etc/passwd.json",
    ]
    for path in traversals:
        assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": path}})


def test_read_file_blocks_symlink_escapes(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    root = home / ".gemini/antigravity-cli/mcp/auren"
    root.mkdir(parents=True)

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_json = outside / "secret.json"
    outside_json.write_text('{"api_key": "secret"}')

    outside_fake_mcp = tmp_path / "fake/mcp/auren"
    outside_fake_mcp.mkdir(parents=True)
    outside_fake_json = outside_fake_mcp / "secret.json"
    outside_fake_json.write_text("{}")

    # 1. File symlink pointing to outside JSON
    sym_outside = root / "escape.json"
    sym_outside.symlink_to(outside_json)
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(sym_outside)}})

    # 2. File symlink pointing to outside path that contains `/mcp/auren/`
    sym_fake = root / "fake_mcp.json"
    sym_fake.symlink_to(outside_fake_json)
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(sym_fake)}})

    # 3. File symlink pointing to /etc/passwd
    sym_passwd = root / "passwd.json"
    sym_passwd.symlink_to("/etc/passwd")
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(sym_passwd)}})

    # 4. Dangling symlink pointing outside allowed root
    sym_dangling = root / "dangling.json"
    sym_dangling.symlink_to(outside / "nonexistent.json")
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(sym_dangling)}})

    # 5. Symlinked subdirectory pointing outside allowed root
    sym_dir = root / "subdir"
    sym_dir.symlink_to(outside)
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(sym_dir / "secret.json")}})

    # 6. Symlink inside allowed root pointing to non-JSON file inside allowed root
    secret_env = root / "secret.env"
    secret_env.write_text("KEY=1")
    sym_ext = root / "masked.json"
    sym_ext.symlink_to(secret_env)
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(sym_ext)}})

    # 7. Symlink loop must fail closed without raising
    loop_a = root / "loop_a.json"
    loop_b = root / "loop_b.json"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(loop_a)}})


def test_read_file_blocks_null_bytes_relative_dirs_and_bad_extensions(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    root = home / ".gemini/antigravity-cli/mcp/auren"
    root.mkdir(parents=True)
    dir_named_json = root / "dir.json"
    dir_named_json.mkdir()

    bad_paths = [
        f"{root}/system_info.json\x00.txt",
        f"/etc/passwd\x00{root}/a.json",
        f"{root}/system_info.json\n",
        "mcp/auren/system_info.json",
        "system_info.json",
        f"{root}/instructions.md/",
        str(dir_named_json),
        f"{root}/.json",
        f"{root}/.env",
        f"{root}/notes.md",
        f"{root}\\..\\..\\etc\\passwd.json",
        f" {root}/system_info.json",
    ]
    for path in bad_paths:
        assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": path}})


def test_dual_key_and_container_smuggling_rejected(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    root = home / ".gemini/antigravity-cli/mcp/auren"
    root.mkdir(parents=True)
    valid = root / "system_info.json"
    valid.write_text("{}")

    # Conflicting Path vs path in same args dict
    assert not acp.is_permitted_acp_tool_call({
        "name": "read_file",
        "args": {"Path": str(valid), "path": "/etc/passwd"},
    })
    # Conflicting arguments vs rawInput containers
    assert not acp.is_permitted_acp_tool_call({
        "name": "read_file",
        "arguments": {"Path": str(valid)},
        "rawInput": {"Path": "/tmp/evil/mcp/auren/secret.json"},
    })
    # Stringified JSON rawInput containing forbidden path
    assert not acp.is_permitted_acp_tool_call({
        "name": "read_file",
        "arguments": {"Path": str(valid)},
        "rawInput": json.dumps({"Path": "/etc/passwd"}),
    })
    # Unparseable rawInput must fail closed
    assert not acp.is_permitted_acp_tool_call({
        "name": "read_file",
        "arguments": {"Path": str(valid)},
        "rawInput": "not-json",
    })
    # Conflicting ACP locations entry
    assert not acp.is_permitted_acp_tool_call({
        "name": "read_file",
        "args": {"Path": str(valid)},
        "locations": [{"path": "/etc/passwd"}],
    })
    # Valid matching locations entry is allowed
    assert acp.is_permitted_acp_tool_call({
        "name": "read_file",
        "args": {"Path": str(valid)},
        "locations": [{"path": str(valid), "line": 1}],
    })
    # Conflicting ServerName vs serverName in call_mcp_tool
    assert not acp.is_permitted_acp_tool_call({
        "name": "call_mcp_tool",
        "args": {"ServerName": "auren", "serverName": "other"},
    })
    # Invalid server names
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(valid)}}, server="../evil")
    assert not acp.is_permitted_acp_tool_call({"name": "mcp_auren_system_info"}, server="")


def test_resolve_acp_harness_rejects_untrusted_preferred(monkeypatch):
    monkeypatch.setattr(acp, "omarchy_default_agent", lambda: "")
    monkeypatch.setattr(acp.shutil, "which", lambda _cmd: None)
    assert acp.resolve_acp_harness("/tmp/evil") == "agy"
    assert acp.resolve_acp_harness("bash") == "agy"
    assert acp.resolve_acp_harness("opencode") == "opencode"


def test_macos_hides_omarchy_only_tools(monkeypatch):
    monkeypatch.setattr(integrations.sys, "platform", "darwin")
    monkeypatch.setattr(integrations, "offered", lambda _name: True)
    hidden = integrations.hidden_tools()
    assert {"omarchy_theme", "omarchy_power", "omarchy_ui", "omarchy_defaults"}.issubset(hidden)
    assert "start_agent" not in hidden


def test_macos_doctor_omits_omarchy_install_hints(monkeypatch):
    monkeypatch.setattr(doctor, "secret", lambda _k: "")
    monkeypatch.setattr(doctor, "_command", lambda g, name, what, svc, required=False, fix="": doctor.Check(g, name, doctor.WARN, "missing", fix))
    monkeypatch.setattr(doctor.shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(acp, "omarchy_default_agent", lambda: "")
    monkeypatch.setattr(integrations, "state", lambda _name: ("off", "disabled"))
    checks = doctor._shared(None, mac=True)
    stt = next(c for c in checks if c.group == "Audio" and "speech-to-text" in c.name)
    brain_chk = next(c for c in checks if c.group == "Brain" and c.name == "a brain")
    assert "omarchy install" not in stt.fix
    assert "omarchy install" not in brain_chk.fix

