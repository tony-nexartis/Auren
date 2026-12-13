"""ACP brain (Agent Client Protocol over stdio JSON-RPC) for Omarchy default agents (`agy`, `opencode`).

Keeps one warm `<harness> acp` process running (just like ClaudeBrain), attaches Auren's own MCP
adapter (`python -m auren.server`) in `session/new`, and strictly auto-approves ONLY `auren` MCP
tool calls while rejecting all built-in shell/file-write tools so every desktop action remains
gated by Auren's own safety system.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from ..config import brain_dir
from ..profile import Profile
from . import prompt

log = logging.getLogger("auren.acp")

ACP_HARNESSES = ("agy", "opencode")
DEFAULT_AGY_MODEL = ""
MAX_CONTEXT = 120_000
INTERRUPT_GRACE = 5.0
LIMIT_WORDS = ("usage limit", "rate limit", "limit reached", "out of usage", "quota", "resource_exhausted")

_DENIED_TOOLS = frozenset({
    "run_command", "bash", "shell", "exec", "terminal",
    "write_file", "edit_file", "delete_file", "patch_file",
    "run_workflow", "invoke_subagent", "swarm",
})
_DANGEROUS_KINDS = frozenset({"execute", "edit", "delete", "move"})
_SERVER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_TOOL_NAME_RE = re.compile(r"^[a-z0-9_.-]+$")
_TOOL_CALL_META_KEYS = frozenset({"toolcallid", "id", "name", "title", "kind", "status"})
_ARG_CONTAINER_KEYS = frozenset({"arguments", "args", "rawinput", "input", "params", "parameters", "toolinput"})
_READ_FILE_PATH_KEYS = frozenset({"path", "file_path", "filepath"})
_READ_FILE_OPT_SCALAR_KEYS = frozenset({
    "startline", "start_line", "endline", "end_line",
    "byteoffset", "byte_offset", "offset", "limit", "linestart", "lineend",
})
_LOCATION_OPT_SCALAR_KEYS = frozenset({"line", "column", "startline", "start_line", "endline", "end_line"})
_CALL_MCP_SERVER_KEYS = frozenset({"servername", "server_name", "server"})
_CALL_MCP_TOOL_KEYS = frozenset({"toolname", "tool_name", "tool", "name"})
_CALL_MCP_ARGS_KEYS = frozenset({"arguments", "args", "input", "params", "parameters"})
_NESTED_SERVER_KEYS = frozenset({"servername", "server_name", "serverid", "server_id", "mcpserver", "mcp_server", "server"})


def _has_symlink_component(path: Path) -> bool:
    """True if any existing component of `path` is a symlink (or unreadable)."""
    cur = Path(path.anchor) if path.is_absolute() else Path.cwd()
    for part in path.parts[1:] if path.is_absolute() else path.parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(st.st_mode):
            return True
    return False


def _xdg_dir(var: str, default: Path) -> Path:
    value = os.environ.get(var, "")
    if value.startswith("/") and "\x00" not in value and "\n" not in value and "\r" not in value:
        p = Path(value)
        if ".." not in p.parts and p != Path("/") and not _has_symlink_component(p):
            return p
    return default


def omarchy_default_agent() -> str:
    """The default coding agent configured in Omarchy (~/.config/omarchy/defaults/agent), or ''."""
    path = _xdg_dir("XDG_CONFIG_HOME", Path.home() / ".config") / "omarchy/defaults/agent"
    try:
        return path.read_text(errors="replace").strip().splitlines()[0].strip().lower()
    except (OSError, IndexError):
        return ""


def resolve_acp_harness(preferred: str = "") -> str:
    """Pick an installed ACP harness: preferred, Omarchy's default agent, or first installed ACP harness."""
    pref = preferred.strip().lower()
    candidates = [pref, omarchy_default_agent(), *ACP_HARNESSES]
    for name in candidates:
        if name in ACP_HARNESSES and shutil.which(name):
            return name
    return pref if pref in ACP_HARNESSES else "agy"


def _effective_tool_name(tool_call: object) -> tuple[str, bool]:
    """Return `(effective_name, from_name)` consistently for permission checks and approval policy."""
    if not isinstance(tool_call, dict):
        return "", False
    raw_name = tool_call.get("name")
    raw_title = tool_call.get("title")
    if raw_name is not None:
        if not isinstance(raw_name, str):
            return "", False
        name = raw_name.strip().lower()
        if name:
            return name, True
    if raw_title is not None:
        if not isinstance(raw_title, str):
            return "", False
        title = raw_title.strip().lower()
        if title:
            return title, False
    return "", False


def _parse_arg_container(val: object) -> tuple[dict | None, bool]:
    """Parse one ACP arg container (dict or JSON-encoded dict string); flag malformed values."""
    if val is None:
        return None, False
    if isinstance(val, dict):
        return val, False
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None, False
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return None, True
        if isinstance(parsed, dict):
            return parsed, False
        return None, True
    return None, True


def _all_arg_dicts(tool_call: dict) -> tuple[list[dict], bool]:
    """Collect all argument dicts across all known ACP container keys (case-insensitive)."""
    dicts: list[dict] = []
    malformed = False
    for key, val in tool_call.items():
        if not isinstance(key, str):
            malformed = True
            continue
        if key.strip().lower() not in _ARG_CONTAINER_KEYS:
            continue
        parsed, bad = _parse_arg_container(val)
        if bad:
            malformed = True
        elif parsed:
            dicts.append(parsed)
    return dicts, malformed


def _extract_tool_args(tool_call: dict) -> dict:
    if not isinstance(tool_call, dict):
        return {}
    dicts, _ = _all_arg_dicts(tool_call)
    return dicts[0] if dicts else {}


def _mcp_schema_roots(server: str) -> tuple[Path, ...]:
    """Known per-user directories where ACP harnesses store MCP tool schemas for `server`."""
    srv = server.strip().lower()
    if not _SERVER_NAME_RE.fullmatch(srv):
        return ()
    try:
        home = Path.home()
    except RuntimeError:
        return ()
    if not home.is_absolute() or ".." in home.parts or home == Path("/"):
        return ()
    try:
        if home.resolve(strict=False) == Path("/"):
            return ()
    except (OSError, RuntimeError, ValueError):
        return ()
    xdg_config = _xdg_dir("XDG_CONFIG_HOME", home / ".config")
    xdg_data = _xdg_dir("XDG_DATA_HOME", home / ".local/share")
    xdg_cache = _xdg_dir("XDG_CACHE_HOME", home / ".cache")
    return (
        home / ".gemini/antigravity-cli/mcp" / srv,
        home / ".gemini/antigravity/mcp" / srv,
        home / ".gemini/mcp" / srv,
        xdg_config / "opencode/mcp" / srv,
        xdg_data / "opencode/mcp" / srv,
        xdg_cache / "opencode/mcp" / srv,
    )


def _is_schema_filename(path: Path) -> bool:
    name = path.name.lower()
    return (name.endswith(".json") and name != ".json") or name == "instructions.md"


def _is_int_scalar(val: object) -> bool:
    return val is None or (isinstance(val, int) and not isinstance(val, bool))


def _is_allowed_mcp_schema_path(raw_path: object, allowed_roots: tuple[Path, ...]) -> bool:
    """Strictly contain `raw_path` within one of `allowed_roots` (regular JSON or instructions.md only)."""
    if not isinstance(raw_path, str) or not allowed_roots:
        return False
    if not raw_path or "\x00" in raw_path or "\n" in raw_path or "\r" in raw_path or "\\" in raw_path:
        return False
    if raw_path != raw_path.strip() or raw_path.endswith("/"):
        return False
    p = Path(raw_path)
    if not p.is_absolute() or ".." in p.parts:
        return False
    if not _is_schema_filename(p):
        return False
    try:
        resolved = p.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return False
    if not _is_schema_filename(resolved):
        return False
    if resolved.exists() and not resolved.is_file():
        return False
    for root in allowed_roots:
        if not isinstance(root, Path):
            continue
        if not root.is_absolute() or ".." in root.parts or root == Path("/"):
            continue
        if _has_symlink_component(root):
            continue
        try:
            root_resolved = root.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            continue
        if root_resolved == Path("/"):
            continue
        if resolved != root_resolved and resolved.is_relative_to(root_resolved):
            return True
    return False


def _validate_locations(locations: object, roots: tuple[Path, ...]) -> tuple[list[str], bool]:
    """Strictly validate ACP `locations` for `read_file`: every entry must be a dict with valid path only."""
    if locations is None:
        return [], True
    if not isinstance(locations, list):
        return [], False
    paths: list[str] = []
    for item in locations:
        if not isinstance(item, dict):
            return [], False
        item_paths: list[str] = []
        for k, v in item.items():
            if not isinstance(k, str):
                return [], False
            kl = k.strip().lower()
            if kl == "path":
                if not isinstance(v, str) or not _is_allowed_mcp_schema_path(v, roots):
                    return [], False
                item_paths.append(v)
            elif kl in _LOCATION_OPT_SCALAR_KEYS:
                if not _is_int_scalar(v):
                    return [], False
            else:
                return [], False
        if not item_paths:
            return [], False
        paths.extend(item_paths)
    return paths, True


def _validate_nested_mcp_args(obj: object, srv: str, depth: int = 0) -> bool:
    """Recursively reject nested server-routing overrides inside `call_mcp_tool` Arguments."""
    if depth > 16:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                return False
            kl = k.strip().lower()
            if kl in _NESTED_SERVER_KEYS:
                if not isinstance(v, str) or v.strip().lower() != srv:
                    return False
            if not _validate_nested_mcp_args(v, srv, depth + 1):
                return False
    elif isinstance(obj, list):
        for item in obj:
            if not _validate_nested_mcp_args(item, srv, depth + 1):
                return False
    return True


def _is_direct_mcp_tool_name(effective: str, srv: str) -> bool:
    escaped = re.escape(srv)
    return bool(re.fullmatch(rf"(?:mcp_{escaped}_|mcp__{escaped}__|{escaped}__)[a-z0-9_]+", effective))


def is_permitted_acp_tool_call(
    tool_call: dict,
    server: str = "auren",
    allowed_roots: tuple[Path, ...] | list[Path] | None = None,
) -> bool:
    """Strict allowlist for ACP `session/request_permission`: allow ONLY Auren's MCP server tools.

    Built-in shell/file tools are unconditionally rejected even if their arguments mention `auren`.
    """
    if not isinstance(tool_call, dict):
        return False
    srv = server.strip().lower()
    if not _SERVER_NAME_RE.fullmatch(srv):
        return False

    # Validate `kind` type before checking tool category; non-MCP calls reject dangerous ACP kinds.
    if "kind" in tool_call and tool_call["kind"] is not None:
        raw_kind = tool_call["kind"]
        if not isinstance(raw_kind, str):
            return False
        kind = raw_kind.strip().lower()
    else:
        kind = ""

    # Explicit blank/whitespace `name` fails closed (never fall through to an untrusted `title`).
    if "name" in tool_call and tool_call["name"] is not None:
        if not isinstance(tool_call["name"], str) or not tool_call["name"].strip():
            return False

    effective, from_name = _effective_tool_name(tool_call)
    if not effective or effective in _DENIED_TOOLS:
        return False

    # 1. Direct MCP tool names for `auren` (strict identifier syntax; requires explicit `name`, never `title` alone).
    # Evaluated before `_DANGEROUS_KINDS` so legitimate `mcp_auren_run_command` (kind="execute") isn't broken.
    if from_name and _is_direct_mcp_tool_name(effective, srv):
        return True

    if kind in _DANGEROUS_KINDS:
        return False

    arg_dicts, malformed = _all_arg_dicts(tool_call)
    if malformed:
        return False

    # 2. Generic `call_mcp_tool` wrapper strictly scoped to `server` (fail-closed on unknown/aliased keys).
    if effective == "call_mcp_tool":
        if kind and kind != "other":
            return False
        targets: list[str] = []
        for k, v in tool_call.items():
            if not isinstance(k, str):
                return False
            kl = k.strip().lower()
            if kl in _TOOL_CALL_META_KEYS or kl in _ARG_CONTAINER_KEYS:
                continue
            if kl in _CALL_MCP_SERVER_KEYS:
                if not isinstance(v, str) or v.strip().lower() != srv:
                    return False
                targets.append(v.strip().lower())
            else:
                return False
        for d in arg_dicts:
            for k, v in d.items():
                if not isinstance(k, str):
                    return False
                kl = k.strip().lower()
                if kl in _CALL_MCP_SERVER_KEYS:
                    if not isinstance(v, str) or v.strip().lower() != srv:
                        return False
                    targets.append(v.strip().lower())
                elif kl in _CALL_MCP_TOOL_KEYS:
                    if not isinstance(v, str) or not _TOOL_NAME_RE.fullmatch(v.strip().lower()):
                        return False
                elif kl in _CALL_MCP_ARGS_KEYS:
                    if v is not None:
                        if not isinstance(v, dict) or not _validate_nested_mcp_args(v, srv):
                            return False
                else:
                    return False
        return bool(targets) and all(t == srv for t in targets)

    # 3. Read-only schema lookup strictly contained under an allowed MCP schema root (JSON or instructions.md only).
    if effective == "read_file":
        if kind and kind not in ("read", "other"):
            return False
        roots = tuple(allowed_roots) if allowed_roots is not None else _mcp_schema_roots(srv)
        if not roots:
            return False
        paths: list[str] = []
        for k, v in tool_call.items():
            if not isinstance(k, str):
                return False
            kl = k.strip().lower()
            if kl in _TOOL_CALL_META_KEYS or kl in _ARG_CONTAINER_KEYS:
                continue
            if kl == "locations":
                loc_paths, ok = _validate_locations(v, roots)
                if not ok:
                    return False
                paths.extend(loc_paths)
            elif kl in _READ_FILE_PATH_KEYS:
                if not isinstance(v, str) or not _is_allowed_mcp_schema_path(v, roots):
                    return False
                paths.append(v)
            else:
                return False
        for d in arg_dicts:
            for k, v in d.items():
                if not isinstance(k, str):
                    return False
                kl = k.strip().lower()
                if kl in _READ_FILE_PATH_KEYS:
                    if not isinstance(v, str) or not _is_allowed_mcp_schema_path(v, roots):
                        return False
                    paths.append(v)
                elif kl in _READ_FILE_OPT_SCALAR_KEYS:
                    if not _is_int_scalar(v):
                        return False
                else:
                    return False
        return bool(paths) and all(_is_allowed_mcp_schema_path(p, roots) for p in paths)

    return False


def _strip_auren_prefix(name: str) -> str:
    for prefix in ("mcp_auren_", "mcp__auren__", "auren__"):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def _speakable(text: str) -> str:
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*|__([^_]+)__", lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"^\s*[-*•]\s+", "", text, flags=re.M)
    return text.replace("~/", "home folder ").strip()


def _mcp_env_list(runtime, session: str) -> list[dict[str, str]]:
    if runtime is None:
        return [{"name": "AUREN_SESSION", "value": session}]
    return [
        {"name": "AUREN_TOOLS", "value": str(runtime.socket)},
        {"name": "AUREN_SESSION", "value": session},
    ]


def _kill_proc_group(proc: subprocess.Popen) -> None:
    """Kill an ACP subprocess and its isolated process group without touching the caller's group."""
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        try:
            if os.getpgid(pid) == pid and pid != os.getpgrp():
                os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if proc.poll() is None:
        proc.kill()


def _read_rpc_response(stdout, req_id: int) -> dict | None:
    for line in stdout:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and msg.get("id") == req_id:
            return msg
    return None


class AcpBrain:
    """Warm ACP brain driving Omarchy's default agent (`agy acp` / `opencode acp`) with Auren's MCP tools."""

    def __init__(self, runtime, session: str = "daemon", harness: str = "", model: str = DEFAULT_AGY_MODEL,
                 effort: str = "low"):
        self.runtime, self.session = runtime, session
        self.harness = harness.strip().lower()
        self.model = model or DEFAULT_AGY_MODEL
        self.effort = effort or "low"
        self._interrupted = self._asking = self._sent = False
        self._asks = 0
        self._lock = threading.Lock()
        self.profile = Profile()
        self.proc: subprocess.Popen | None = None
        self._session_id = ""
        self._first_turn = True
        self._rpc_id = 0
        self.context_tokens = 0
        self._stderr: list[str] = []

    @property
    def active_harness(self) -> str:
        return resolve_acp_harness(self.harness)

    def _next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def _write_locked(self, obj: dict) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _rpc_sync(self, method: str, params: dict, timeout: float = 25.0) -> dict:
        req_id = self._next_id()
        with self._lock:
            self._write_locked({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        assert self.proc is not None and self.proc.stdout is not None
        for line in self.proc.stdout:
            if time.monotonic() > deadline:
                raise TimeoutError(f"ACP {method} timed out")
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == req_id:
                if "error" in msg and msg["error"] is not None:
                    raise RuntimeError(f"ACP {method} error: {msg['error']}")
                return msg.get("result") or {}
        raise RuntimeError(f"ACP process closed during {method}: " + "".join(self._stderr)[-400:])

    def _command(self) -> list[str]:
        return [self.active_harness, "acp"]

    def start(self) -> None:
        from . import BrainError

        self.stop()
        workdir = brain_dir()
        cmd = self._command()
        try:
            self.proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, bufsize=1, cwd=workdir, env=dict(os.environ),
                start_new_session=True,
            )
        except FileNotFoundError as e:
            raise BrainError(f"Omarchy agent '{cmd[0]}' isn't installed (no {cmd[0]} command)") from e
        except OSError as e:
            raise BrainError(f"Omarchy agent '{cmd[0]}' can't start: {e}") from e
        self._stderr = []
        self._rpc_id = 0
        self._session_id = ""
        self._first_turn = True
        self.context_tokens = 0
        threading.Thread(target=self._drain_stderr, daemon=True).start()

        try:
            self._rpc_sync("initialize", {"protocolVersion": 1, "clientCapabilities": {}}, timeout=15.0)
            mcp_servers = [{
                "name": "auren",
                "command": sys.executable,
                "args": ["-m", "auren.server"],
                "env": _mcp_env_list(self.runtime, self.session),
            }]
            sess = self._rpc_sync("session/new", {"cwd": str(workdir), "mcpServers": mcp_servers}, timeout=25.0)
            self._session_id = str(sess.get("sessionId") or "")
            if not self._session_id:
                raise RuntimeError("ACP session/new returned no sessionId")
            if self.model:
                try:
                    self._rpc_sync("session/set_model", {"sessionId": self._session_id, "modelId": self.model}, timeout=8.0)
                except Exception as e:  # noqa: BLE001
                    log.debug("acp set_model(%s) skipped: %s", self.model, e)
            if self.effort:
                try:
                    self._rpc_sync("session/set_config_option",
                                   {"sessionId": self._session_id, "configId": "thought_level", "value": self.effort},
                                   timeout=5.0)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:
            self.stop()
            raise BrainError(f"ACP agent '{cmd[0]}' failed to initialize: {e}") from e

    def _drain_stderr(self) -> None:
        if not self.proc or not self.proc.stderr:
            return
        for line in self.proc.stderr:
            self._stderr.append(line)
            del self._stderr[:-50]

    def interrupt(self) -> None:
        ask = self._asks
        if not self._lock.acquire(timeout=INTERRUPT_GRACE):
            proc = self.proc
            if self._asking and self._asks == ask:
                self._interrupted = True
                if proc and proc.poll() is None:
                    _kill_proc_group(proc)
            return
        try:
            if not self._asking or self._asks != ask:
                return
            self._interrupted = True
            if not self._sent:
                return
            proc = self.proc
            if proc is None or proc.poll() is not None or not self._session_id:
                return
            timer = threading.Timer(INTERRUPT_GRACE, self._kill_if_asking, (proc, ask))
            timer.daemon = True
            timer.start()
            try:
                self._write_locked({
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self._session_id},
                })
            except (OSError, ValueError):
                _kill_proc_group(proc)
        finally:
            self._lock.release()

    def _kill_if_asking(self, proc: subprocess.Popen, ask: int) -> None:
        got = self._lock.acquire(timeout=1)
        try:
            if self._asking and self._asks == ask and proc.poll() is None:
                log.warning("acp agent didn't stop within %ss: killing it", INTERRUPT_GRACE)
                _kill_proc_group(proc)
        finally:
            if got:
                self._lock.release()

    def stop(self) -> None:
        proc = self.proc
        self.proc = None
        self._session_id = ""
        self._first_turn = True
        if proc:
            if proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    _kill_proc_group(proc)
                    proc.wait(timeout=2)
            _kill_proc_group(proc)

    def _handle_permission(self, msg: dict) -> None:
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        options = params.get("options") if isinstance(params.get("options"), list) else []
        allow_once = next((o.get("optionId") for o in options if isinstance(o, dict) and o.get("kind") == "allow_once"), None)
        allow_always = next((o.get("optionId") for o in options if isinstance(o, dict) and o.get("kind") == "allow_always"), None)
        reject = next((o.get("optionId") for o in options if isinstance(o, dict) and o.get("kind") in ("reject_once", "reject_always")), None)

        effective, from_name = _effective_tool_name(tool_call)
        is_generic = effective in ("read_file", "call_mcp_tool") or not from_name
        allow_id = allow_once or (None if is_generic else allow_always)
        sid = params.get("sessionId")
        sid_ok = bool(self._session_id) and isinstance(sid, str) and sid == self._session_id
        permitted = sid_ok and is_permitted_acp_tool_call(tool_call, server="auren")
        chosen = allow_id if permitted else reject
        outcome = {"outcome": "selected", "optionId": chosen} if chosen else {"outcome": "cancelled"}
        if not permitted:
            log.warning("acp denied non-auren tool call: %s", effective or tool_call)
        with self._lock:
            self._write_locked({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"outcome": outcome}})

    def ask(self, transcript: str) -> Iterator[tuple]:
        from . import Interrupted, _cancelled

        if self.proc is None or self.proc.poll() is not None or not self._session_id or self.context_tokens > MAX_CONTEXT:
            self.start()
        with self._lock:
            self._asks += 1
            self._interrupted, self._asking, self._sent = False, True, False
        try:
            if _cancelled(self.runtime, self.session):
                raise Interrupted("cancelled")
            yield from self._ask(transcript)
        finally:
            with self._lock:
                self._asking = False

    def _ask(self, transcript: str) -> Iterator[tuple]:
        from . import BrainError, Interrupted, UsageLimit, _cancelled

        pending = self.runtime.summary(self.session) if self.runtime is not None else ""
        level = self.runtime.level if self.runtime is not None else "ask"
        user_msg = prompt.user_message(transcript, self.profile.live_context(), pending=pending, level=level)
        if self._first_turn:
            sys_block = prompt.system_prompt(self.profile.static_context())
            full_msg = (
                f"<system_instructions>\n{sys_block}\n\n"
                "CRITICAL: Act ONLY through the `auren` MCP tools (names starting with `mcp_auren_`). "
                "Never call built-in shell, file, or subagent tools — they will be rejected.\n"
                f"</system_instructions>\n\n{user_msg}"
            )
            self._first_turn = False
        else:
            full_msg = user_msg

        sent = time.perf_counter()
        req_id = self._next_id()
        with self._lock:
            if self._interrupted or _cancelled(self.runtime, self.session):
                raise Interrupted("cancelled")
            try:
                self._write_locked({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": self._session_id,
                        "prompt": [{"type": "text", "text": full_msg}],
                    },
                })
            except (OSError, ValueError) as e:
                self.proc = None
                if self._interrupted:
                    raise Interrupted("cancelled") from e
                raise BrainError("the ACP brain process stopped: " + "".join(self._stderr)[-500:]) from e
            self._sent = True

        seen_tools: dict[str, str] = {}
        chunks: list[str] = []
        assert self.proc is not None and self.proc.stdout is not None
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue

            method = msg.get("method")
            if method == "session/request_permission":
                try:
                    self._handle_permission(msg)
                except (OSError, ValueError):
                    break
                continue

            if method == "session/update":
                params = msg.get("params")
                if not isinstance(params, dict) or not self._session_id or params.get("sessionId") != self._session_id:
                    continue
                upd = params.get("update")
                if not isinstance(upd, dict):
                    continue
                su = upd.get("sessionUpdate")
                if su == "tool_call":
                    call_id = str(upd.get("toolCallId") or "")
                    raw_name = str(upd.get("name") or upd.get("title") or "")
                    clean = _strip_auren_prefix(raw_name)
                    if call_id and call_id not in seen_tools:
                        seen_tools[call_id] = clean
                        yield ("tool", clean, _extract_tool_args(upd))
                elif su == "tool_call_update":
                    call_id = str(upd.get("toolCallId") or "")
                    status = str(upd.get("status") or "").lower()
                    if status in ("completed", "failed", "error"):
                        clean = seen_tools.get(call_id) or _strip_auren_prefix(str(upd.get("name") or "?"))
                        out_text = str(upd.get("rawOutput") or upd.get("content") or status)
                        yield ("result", clean, out_text[:600])
                elif su == "agent_message_chunk":
                    content = upd.get("content") or {}
                    if content.get("type") == "text" and content.get("text"):
                        chunks.append(str(content["text"]))
                elif su == "usage_update":
                    used = upd.get("used")
                    if isinstance(used, int) and used > 0:
                        self.context_tokens = used
                continue

            if msg.get("id") == req_id:
                if self._interrupted:
                    raise Interrupted("cancelled")
                if "error" in msg and msg["error"] is not None:
                    err = str(msg["error"])
                    if any(w in err.lower() for w in LIMIT_WORDS):
                        raise UsageLimit(err[:300])
                    raise BrainError(err[:300])
                res = msg.get("result") or {}
                if res.get("stopReason") == "cancelled":
                    raise Interrupted("cancelled")
                usage = res.get("usage") or {}
                if isinstance(usage.get("totalTokens"), int) and usage["totalTokens"] > 0:
                    self.context_tokens = usage["totalTokens"]
                text = _speakable("".join(chunks).strip())
                yield ("say", text)
                yield ("done", {
                    "seconds": round(time.perf_counter() - sent, 2),
                    "context_tokens": self.context_tokens,
                    "turns": None,
                    "brain": self.active_harness,
                })
                return

        if self._interrupted:
            self.proc = None
            raise Interrupted("cancelled")
        raise BrainError("the ACP brain process stopped: " + "".join(self._stderr)[-500:])


def acp_judge_verdict(rules: str, payload_json: str, deadline: float, image: bytes | None = None,
                      model: str = DEFAULT_AGY_MODEL) -> str:
    """Run one isolated ACP judge turn (zero MCP servers, optional JPEG image) and return the raw text."""
    harness = resolve_acp_harness()
    if not shutil.which(harness):
        return ""
    workdir = brain_dir()
    try:
        proc = subprocess.Popen(
            [harness, "acp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, cwd=workdir, start_new_session=True,
        )
    except OSError:
        return ""

    timer = threading.Timer(max(0.0, deadline - time.monotonic()), _kill_proc_group, (proc,))
    timer.daemon = True
    timer.start()
    try:
        assert proc.stdin is not None and proc.stdout is not None

        def send(obj: dict) -> None:
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}}})
        init_msg = _read_rpc_response(proc.stdout, 1)
        if not init_msg or init_msg.get("error") is not None:
            return ""
        send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(workdir), "mcpServers": []}})
        sess_msg = _read_rpc_response(proc.stdout, 2)
        sid = str(((sess_msg or {}).get("result") or {}).get("sessionId") or "")
        if not sid:
            return ""
        if model:
            send({"jsonrpc": "2.0", "id": 3, "method": "session/set_model", "params": {"sessionId": sid, "modelId": model}})
            _read_rpc_response(proc.stdout, 3)
        blocks: list[dict] = [{"type": "text", "text": f"{rules}\n\nInput:\n{payload_json}"}]
        if image is not None:
            blocks.append({"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(image).decode()})
        send({"jsonrpc": "2.0", "id": 4, "method": "session/prompt", "params": {"sessionId": sid, "prompt": blocks}})
        chunks: list[str] = []
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("method") == "session/request_permission":
                # Judge never runs tools.
                send({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"outcome": {"outcome": "cancelled"}}})
                continue
            if msg.get("method") == "session/update":
                params = msg.get("params")
                if not isinstance(params, dict) or params.get("sessionId") != sid:
                    continue
                upd = params.get("update")
                if isinstance(upd, dict) and upd.get("sessionUpdate") == "agent_message_chunk":
                    c = upd.get("content") or {}
                    if isinstance(c, dict) and c.get("type") == "text" and c.get("text"):
                        chunks.append(str(c["text"]))
            elif msg.get("id") == 4:
                return "".join(chunks).strip()
        return ""
    except (OSError, ValueError, json.JSONDecodeError):
        return ""
    finally:
        timer.cancel()
        _kill_proc_group(proc)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
