"""Security regression tests for ACP path containment, arg smuggling, harness resolution, and macOS isolation."""

from __future__ import annotations

import io
import json
import os
import types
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


def test_alternate_containers_nested_dicts_and_case_aliases_rejected(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    root = home / ".gemini/antigravity-cli/mcp/auren"
    root.mkdir(parents=True)
    valid = root / "system_info.json"
    valid.write_text("{}")

    # Legitimate read_file with optional integer line bounds
    assert acp.is_permitted_acp_tool_call({
        "name": "read_file",
        "args": {"Path": str(valid), "StartLine": 1, "EndLine": 40},
    })

    # Alternate containers carrying forbidden paths must fail closed
    for container in ("input", "params", "parameters", "toolInput", "RAW_INPUT_UNKNOWN"):
        assert not acp.is_permitted_acp_tool_call({
            "name": "read_file",
            "args": {"Path": str(valid)},
            container: {"Path": "/etc/passwd"},
        })

    # Case/alias variants and extra unrecognized keys inside read_file args must fail closed
    bad_arg_dicts = [
        {"Path": str(valid), "PATH": "/etc/passwd"},
        {"Path": str(valid), "FILE_PATH": "/etc/passwd"},
        {"Path": str(valid), "filePath": "/etc/passwd"},
        {"Path": str(valid), "uri": "file:///etc/passwd"},
        {"Path": str(valid), "file": "/etc/passwd"},
        {"Path": str(valid), "target_file": "/etc/passwd"},
        {"Path": str(valid), "AbsolutePath": "/etc/passwd"},
        {"Path": str(valid), "paths": [str(valid), "/etc/passwd"]},
        {"Path": str(valid), "nested": {"path": "/etc/passwd"}},
        {"Path": str(valid), "StartLine": {"path": "/etc/passwd"}},
        {"Path": str(valid), "StartLine": True},
        {"AbsolutePath": str(valid)},
    ]
    for bad_args in bad_arg_dicts:
        assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": bad_args})

    # Unknown top-level key on read_file must fail closed
    assert not acp.is_permitted_acp_tool_call({
        "name": "read_file",
        "args": {"Path": str(valid)},
        "target_file": "/etc/passwd",
    })

    # Alternate containers, case/alias keys, and nested overrides on call_mcp_tool must fail closed
    assert acp.is_permitted_acp_tool_call({
        "name": "call_mcp_tool",
        "args": {"ServerName": "auren", "ToolName": "system_info", "Arguments": {"what": "battery"}},
    })
    bad_mcp_calls = [
        {"name": "call_mcp_tool", "args": {"ServerName": "auren", "SERVERNAME": "evil"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "auren", "serverId": "evil"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "auren"}, "input": {"ServerName": "evil"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "auren"}, "params": {"ServerName": "evil"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "auren"}, "parameters": {"ServerName": "evil"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "auren"}, "toolInput": {"ServerName": "evil"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "auren", "Arguments": {"serverName": "evil"}}},
        {"name": "call_mcp_tool", "args": {"ServerName": "auren", "Arguments": {"nested": [{"serverId": "evil"}]}}},
        {"name": "call_mcp_tool", "args": {"ServerName": "auren", "Arguments": "not-a-dict"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "auren"}, "extra": {"ServerName": "evil"}},
    ]
    for call in bad_mcp_calls:
        assert not acp.is_permitted_acp_tool_call(call)


def test_locations_strict_validation(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    root = home / ".gemini/antigravity-cli/mcp/auren"
    root.mkdir(parents=True)
    valid = root / "system_info.json"
    valid.write_text("{}")

    bad_locations = [
        {"path": str(valid)},                           # not a list
        ["/etc/passwd"],                                # non-dict item
        [{}],                                           # missing path key
        [{"line": 1}],                                  # missing path key
        [{"Path": "/etc/passwd"}],                      # uppercase Path outside root
        [{"path": str(valid), "Path": "/etc/passwd"}],  # duplicate case-variant key
        [{"path": str(valid), "uri": "file:///etc/passwd"}],
        [{"uri": f"file://{valid}"}],
        [{"path": str(valid), "extra": "x"}],
        [{"path": str(valid), "line": {"nested": "/etc/passwd"}}],
        [{"path": str(valid), "line": True}],
    ]
    for locs in bad_locations:
        assert not acp.is_permitted_acp_tool_call({
            "name": "read_file",
            "args": {"Path": str(valid)},
            "locations": locs,
        })


def test_dangerous_kinds_empty_mcp_suffix_and_untrusted_title_rejected(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    root = home / ".gemini/antigravity-cli/mcp/auren"
    root.mkdir(parents=True)
    valid = root / "system_info.json"
    valid.write_text("{}")

    # Direct MCP tools with explicit `name` allow valid string ACP kinds (e.g. `mcp_auren_run_command` with kind="execute"),
    # while non-string kinds, untrusted titles, and non-MCP / generic tools with dangerous kinds remain rejected.
    for kind in ("execute", "edit", "delete", "move", "EXECUTE"):
        assert acp.is_permitted_acp_tool_call({"name": "mcp_auren_run_command", "kind": kind})
        assert acp.is_permitted_acp_tool_call({"name": "mcp__auren__run_command", "kind": kind})
        assert acp.is_permitted_acp_tool_call({"name": "auren__close_window", "kind": kind})
        assert not acp.is_permitted_acp_tool_call({"name": "run_command", "kind": kind})
        assert not acp.is_permitted_acp_tool_call({"name": "custom_tool", "kind": kind})
        assert not acp.is_permitted_acp_tool_call({"title": "mcp_auren_run_command", "kind": kind})
        assert not acp.is_permitted_acp_tool_call({"name": "read_file", "kind": kind, "args": {"Path": str(valid)}})
        assert not acp.is_permitted_acp_tool_call({"name": "call_mcp_tool", "kind": kind, "args": {"ServerName": "auren"}})

    assert not acp.is_permitted_acp_tool_call({"name": "mcp_auren_system_info", "kind": 123})
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "kind": 123, "args": {"Path": str(valid)}})
    assert not acp.is_permitted_acp_tool_call({"name": "call_mcp_tool", "kind": 123, "args": {"ServerName": "auren"}})

    # Empty or invalid direct MCP tool suffixes must fail closed
    for bad_name in ("mcp_auren_", "mcp__auren__", "auren__", "mcp_auren_foo bar", "mcp_auren_foo;rm", "mcp_auren_-bad"):
        assert not acp.is_permitted_acp_tool_call({"name": bad_name})

    # Untrusted title alone must never approve direct MCP tools or explicit whitespace name
    assert not acp.is_permitted_acp_tool_call({"title": "mcp_auren_system_info"})
    assert not acp.is_permitted_acp_tool_call({"title": "Read file", "args": {"Path": str(valid)}})
    assert not acp.is_permitted_acp_tool_call({"name": "   ", "title": "read_file", "args": {"Path": str(valid)}})
    assert not acp.is_permitted_acp_tool_call({"name": "   ", "title": "mcp_auren_system_info"})


def test_allowed_roots_home_and_non_regular_file_hardening(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    root = home / ".gemini/antigravity-cli/mcp/auren"
    root.mkdir(parents=True)
    valid = root / "system_info.json"
    valid.write_text("{}")

    # Empty, relative, parent-traversing, or root `/` allowed_roots must fail closed
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(valid)}}, allowed_roots=[])
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(valid)}}, allowed_roots=[Path("/")])
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(valid)}}, allowed_roots=[Path("mcp/auren")])
    assert not acp.is_permitted_acp_tool_call(
        {"name": "read_file", "args": {"Path": str(valid)}},
        allowed_roots=[root / "sub/.."],
    )

    # HOME=/ must fail closed
    monkeypatch.setenv("HOME", "/")
    assert acp._mcp_schema_roots("auren") == ()
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": "/.gemini/mcp/auren/a.json"}})

    # Non-regular file (FIFO named pipe) inside allowed root must be rejected
    monkeypatch.setenv("HOME", str(home))
    fifo = root / "pipe.json"
    os.mkfifo(fifo)
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(fifo)}})


def test_handle_permission_never_grants_allow_always_on_generic_or_whitespace_name(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    root = home / ".gemini/antigravity-cli/mcp/auren"
    root.mkdir(parents=True)
    valid = root / "system_info.json"
    valid.write_text("{}")

    def run_perm(tool_call: dict, options: list[dict], session_id: str | None = "sess-1", active_sid: str = "sess-1") -> dict:
        brain = acp.AcpBrain(runtime=None)
        brain._session_id = active_sid
        buf = io.StringIO()
        brain.proc = types.SimpleNamespace(stdin=buf)
        params: dict = {"toolCall": tool_call, "options": options}
        if session_id is not None:
            params["sessionId"] = session_id
        brain._handle_permission({"id": 7, "params": params})
        return json.loads(buf.getvalue())["result"]["outcome"]

    always_only = [
        {"optionId": "aa", "kind": "allow_always"},
        {"optionId": "rej", "kind": "reject_once"},
    ]
    with_once = [
        {"optionId": "ao", "kind": "allow_once"},
        {"optionId": "aa", "kind": "allow_always"},
        {"optionId": "rej", "kind": "reject_once"},
    ]

    # Whitespace name + title="read_file" must be rejected and NEVER grant allow_always
    out = run_perm({"name": "   ", "title": "read_file", "args": {"Path": str(valid)}}, always_only)
    assert out == {"outcome": "selected", "optionId": "rej"}

    out = run_perm({"name": "   ", "title": "read_file", "args": {"Path": str(valid)}}, with_once)
    assert out == {"outcome": "selected", "optionId": "rej"}

    # Missing name + title="read_file" (kind=read) never gets allow_always; only allow_once
    assert run_perm({"title": "read_file", "kind": "read", "args": {"Path": str(valid)}}, always_only) == {"outcome": "cancelled"}
    assert run_perm({"title": "read_file", "kind": "read", "args": {"Path": str(valid)}}, with_once) == {
        "outcome": "selected", "optionId": "ao",
    }

    # Explicit read_file / call_mcp_tool never get allow_always
    assert run_perm({"name": "read_file", "args": {"Path": str(valid)}}, always_only) == {"outcome": "cancelled"}
    assert run_perm({"name": "call_mcp_tool", "args": {"ServerName": "auren"}}, always_only) == {"outcome": "cancelled"}

    # Direct MCP tool with explicit name may use allow_always when allow_once is absent
    assert run_perm({"name": "mcp_auren_system_info"}, always_only) == {"outcome": "selected", "optionId": "aa"}

    # Untrusted title claiming direct MCP tool is rejected
    assert run_perm({"title": "mcp_auren_system_info"}, with_once) == {"outcome": "selected", "optionId": "rej"}

    # Missing, empty, or mismatched sessionId must deny permission even for valid direct MCP tools
    assert run_perm({"name": "mcp_auren_system_info"}, with_once, session_id=None) == {"outcome": "selected", "optionId": "rej"}
    assert run_perm({"name": "mcp_auren_system_info"}, with_once, session_id="other-sess") == {"outcome": "selected", "optionId": "rej"}
    assert run_perm({"name": "mcp_auren_system_info"}, with_once, session_id="", active_sid="") == {
        "outcome": "selected", "optionId": "rej",
    }


def test_read_file_blocks_symlinked_root_components_and_xdg_symlinks(monkeypatch, tmp_path):
    home = _setup_home(monkeypatch, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.json").write_text('{"secret": 1}')

    # Symlinked ~/.gemini/mcp/auren root must be rejected via lstat
    gemini_parent = home / ".gemini/mcp"
    gemini_parent.mkdir(parents=True)
    (gemini_parent / "auren").symlink_to(outside)
    assert not acp.is_permitted_acp_tool_call({"name": "read_file", "args": {"Path": str(gemini_parent / "auren/secret.json")}})

    # Symlinked intermediate component (~/.gemini/antigravity-cli -> outside) must be rejected
    (home / ".gemini/antigravity-cli").symlink_to(outside)
    assert not acp.is_permitted_acp_tool_call({
        "name": "read_file",
        "args": {"Path": str(home / ".gemini/antigravity-cli/mcp/auren/secret.json")},
    })

    # Symlinked XDG_CONFIG_HOME must be rejected in _xdg_dir()
    xdg_sym = tmp_path / "xdg_sym"
    xdg_sym.symlink_to(outside)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_sym))
    assert acp._xdg_dir("XDG_CONFIG_HOME", home / ".config") == home / ".config"

    # Symlinked explicit allowed_roots must be rejected
    assert not acp.is_permitted_acp_tool_call(
        {"name": "read_file", "args": {"Path": str(outside / "secret.json")}},
        allowed_roots=(xdg_sym,),
    )


def test_acp_session_update_filtering_process_group_cleanup_and_judge_init_loop(monkeypatch, tmp_path):
    # 1. session/update ignores events whose sessionId does not match active self._session_id
    brain = acp.AcpBrain(runtime=None)
    brain._session_id = "sess-real"
    brain._first_turn = False
    stdout_lines = [
        json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": "sess-other", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "spoofed "}}},
        }) + "\n",
        json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "missing-sid "}}},
        }) + "\n",
        json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": "sess-real", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "real reply"}}},
        }) + "\n",
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn"}}) + "\n",
    ]
    brain.proc = types.SimpleNamespace(
        stdin=io.StringIO(),
        stdout=iter(stdout_lines),
        poll=lambda: None,
    )
    events = list(brain._ask("hi"))
    assert ("say", "real reply") in events
    assert not any("spoofed" in str(ev) or "missing-sid" in str(ev) for ev in events)

    # 2. AcpBrain.start() launches with start_new_session=True and stop() kills process group via os.killpg
    popen_calls = []
    killpg_calls = []

    class FakeProc:
        def __init__(self):
            self.pid = 42424
            self.stdin = io.StringIO()
            self.stdout = iter([
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}) + "\n",
                json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s-42"}}) + "\n",
            ])
            self.stderr = iter([])
            self._alive = True

        def poll(self):
            return None if self._alive else 0

        def wait(self, timeout=None):
            self._alive = False
            return 0

        def kill(self):
            self._alive = False

    def fake_popen(*args, **kwargs):
        popen_calls.append(kwargs)
        return FakeProc()

    monkeypatch.setattr(acp, "brain_dir", lambda: tmp_path)
    monkeypatch.setattr(acp.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(acp.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(acp.os, "getpgrp", lambda: 11111)
    monkeypatch.setattr(acp.os, "killpg", lambda pid, sig: killpg_calls.append((pid, sig)))

    b2 = acp.AcpBrain(runtime=None, harness="agy", effort="")
    b2.start()
    assert popen_calls and popen_calls[0].get("start_new_session") is True
    b2.stop()
    assert killpg_calls and killpg_calls[0][0] == 42424

    # 3. acp_judge_verdict loops readline() until id == 1 even if noise/notifications arrive before initialize reply
    monkeypatch.setattr(acp, "resolve_acp_harness", lambda: "agy")
    monkeypatch.setattr(acp.shutil, "which", lambda _cmd: "/usr/bin/agy")

    class FakeJudgeProc:
        def __init__(self):
            self.pid = 52525
            self.stdin = io.StringIO()
            self.stdout = iter([
                "non-json-banner\n",
                json.dumps({"jsonrpc": "2.0", "method": "startup/notice", "params": {}}) + "\n",
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}) + "\n",
                json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "j-1"}}) + "\n",
                json.dumps({
                    "jsonrpc": "2.0", "method": "session/update",
                    "params": {"sessionId": "wrong", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "BAD"}}},
                }) + "\n",
                json.dumps({
                    "jsonrpc": "2.0", "method": "session/update",
                    "params": {"sessionId": "j-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": '{"allow": true}'}}},
                }) + "\n",
                json.dumps({"jsonrpc": "2.0", "id": 4, "result": {}}) + "\n",
            ])

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(acp.subprocess, "Popen", lambda *a, **k: FakeJudgeProc())
    verdict = acp.acp_judge_verdict("rules", "{}", acp.time.monotonic() + 5.0)
    assert verdict == '{"allow": true}'


def test_macos_doctor_omits_omarchy_install_hints(monkeypatch):
    monkeypatch.setattr(doctor, "secret", lambda _k: "")
    monkeypatch.setattr(doctor, "_command", lambda g, name, what, svc, required=False, fix="": doctor.Check(g, name, doctor.WARN, "missing", fix))
    monkeypatch.setattr(doctor.shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(acp, "omarchy_default_agent", lambda: "agy")
    monkeypatch.setattr(integrations, "state", lambda _name: ("off", "disabled"))
    checks = doctor._shared(None, mac=True)
    assert all("omarchy install" not in c.fix for c in checks)
    assert not any(c.name == "agy" and "Omarchy" in c.detail for c in checks)

