"""~/.config/auren/config.toml: the user's settings.

The daemon keeps them as a flat dict (voice, voiceName, speed, ..., brain, effort); the file
groups them in sections. The bar panel and auren-ctl change some of them through the daemon, which
rewrites only those values: comments and anything else in the file are kept.

    auren config                    # every setting, and whether it's the default
    auren config set voice.speed 1.1
    auren config get brain.mode
    auren config edit               # in $EDITOR, checked afterwards
    auren config path

A running daemon picks up changes made here (auren config sends it `reload`). The old settings.json
is migrated once, then kept as settings.json.bak.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomlkit

from .config import CONFIG_FILE
from .config import SETTINGS as LEGACY
from .ears import EARS_BACKENDS
from .safety import LEVELS as SAFETY_LEVELS
from .voice import DEFAULT_VOICE, TUNING, VOICES

log = logging.getLogger("auren.settings")

MODES = ("auto", "omarchy", "claude", "codex")            # Brain.MODES
EFFORTS = ("low", "medium", "high", "xhigh", "max")       # Brain.EFFORTS
CODEX_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")   # Brain.CODEX_EFFORTS


def _boolean(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    word = str(v).strip().lower()
    if word in ("true", "on", "yes", "1"):
        return True
    if word in ("false", "off", "no", "0"):
        return False
    raise ValueError("true or false")


def _number(low: float, high: float, whole: bool = False) -> Callable[[Any], float | int]:
    def check(v: Any) -> float | int:
        if isinstance(v, bool):
            raise ValueError(f"a number from {low} to {high}")
        try:
            n = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"a number from {low} to {high}") from None
        if not low <= n <= high:
            raise ValueError(f"from {low} to {high}")
        return int(round(n)) if whole else round(n, 2)
    return check


def _choice(*options: str) -> Callable[[Any], str]:
    def check(v: Any) -> str:
        if str(v) not in options:
            raise ValueError(" or ".join(options))
        return str(v)
    return check


def _switch(v: Any) -> str | bool:
    """auto (use it if it's installed), true or false."""
    if str(v).strip().lower() == "auto":
        return "auto"
    try:
        return _boolean(v)
    except ValueError:
        raise ValueError("auto, true or false") from None


def _name(v: Any) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][\w .+-]{0,40}", str(v)):
        raise ValueError("auto or a name")
    return str(v)


def _model(v: Any) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][\w.:\[\]/-]{0,80}", str(v)):
        raise ValueError("a model name like haiku or gpt-6-luna")
    return str(v)


def _optional_model(v: Any) -> str:
    s = str(v).strip()
    return _model(s) if s else ""


def _folders(v: Any) -> list[str]:
    items = [v] if isinstance(v, str) else v
    if not isinstance(items, list) or not all(isinstance(x, str) and x.strip() for x in items):
        raise ValueError("a list of folders")
    return [x.strip() for x in items]


def _paths_by_name(v: Any) -> dict[str, str]:
    if not isinstance(v, dict) or not all(isinstance(k, str) and isinstance(x, str) for k, x in v.items()):
        raise ValueError('a table like { chrome = "/tmp/open-browser-use-chrome" }')
    return {k.lower(): x for k, x in v.items()}


def _voice_name(v: Any) -> str:
    """One of voice.VOICES, in any case (everly is Everly)."""
    found = next((name for name in VOICES if name.lower() == str(v).strip().lower()), None)
    if found is None:
        *rest, last = VOICES
        raise ValueError(", ".join(rest) + " or " + last)
    return found


@dataclass(frozen=True)
class Key:
    path: str           # where it lives in config.toml: "section.name", or "name" at the top
    flat: str           # its name in the daemon's dict (and the old settings.json)
    default: Any
    check: Callable[[Any], Any]
    help: str


# Ranges and defaults come from voice.TUNING (decision 0001).
_SPEED, _VOLUME, _PAUSE = TUNING["speed"], TUNING["volume"], TUNING["pause"]
KEYS = [
    Key("voice.enabled", "voice", True, _boolean, "Speak replies (false: they only show in the mascot's bubble)"),
    Key("voice.name", "voiceName", DEFAULT_VOICE, _voice_name,
        "Phonon voice: " + ", ".join(f"{name} ({accent})" for name, accent in VOICES.items())),
    Key("voice.speed", "speed", _SPEED[0], _number(*_SPEED[1:]), f"How fast it speaks: {_SPEED[1]} to {_SPEED[2]}"),
    Key("voice.volume", "volume", _VOLUME[0], _number(*_VOLUME[1:]), "Volume relative to the system's: 0.1 to 1"),
    Key("voice.pause", "pause", _PAUSE[0], _number(*_PAUSE[1:]), "Silence between sentences in seconds: 0 to 1"),
    Key("listen.autosend", "autosend", False, _boolean,
        "Send by itself when you stop talking (false: after 3 s of quiet it reminds you to press Super+A, after 12 s it sends)"),
    Key("listen.autosend_after", "autosendAfter", 5, _number(1, 15),
        "With autosend on: seconds without new words before it sends, 1 to 15"),
    Key("listen.backend", "listen.backend", "auto", _choice(*EARS_BACKENDS),
        "Speech-to-text backend: auto (AssemblyAI if key is set, else Omarchy's Superwhisper), omarchy, superwhisper or assemblyai"),
    Key("brain.mode", "brain", "auto", _choice(*MODES),
        "Who answers: omarchy (Omarchy's default agent, e.g. agy via ACP), auto (Claude Code, Codex on limit, or Omarchy ACP), claude or codex"),
    Key("brain.omarchy_model", "brain.omarchy_model", "", _optional_model,
        "Model for Omarchy's ACP agent (empty uses the agent's configured default)"),
    Key("brain.effort", "effort", "low", _choice(*EFFORTS), "Claude / Omarchy ACP effort: low, medium, high, xhigh or max"),
    Key("brain.claude_model", "brain.claude_model", "haiku", _model,
        "Claude Code's --model: haiku, sonnet, opus, or a full model id"),
    Key("brain.codex_model", "brain.codex_model", "gpt-6-luna", _model, "Codex's model (codex exec -m)"),
    Key("brain.codex_effort", "brain.codex_effort", "low", _choice(*CODEX_EFFORTS),
        "Codex's reasoning effort: minimal, low, medium, high or xhigh"),
    Key("safety.level", "safety", "ask", _choice(*SAFETY_LEVELS),
        "How much Auren asks before a risky action: ask (every time), task (once per task: a yes covers the rest of it), "
        "free (auto: windows and files just run; sending, publishing, root, packages, secrets, buying and wiping still ask) "
        "or never (full access: nothing asks)"),
    Key("integrations.herdr", "integrations.herdr", "auto", _switch,
        "Coding agents and commands in herdr tabs: auto (if herdr is installed), true or false. Without it, commands run in the background"),
    Key("integrations.browser", "integrations.browser", "auto", _switch,
        "Browser tools through Open Browser Use: auto (on; when it isn't set up they offer to set it up), true or false"),
    Key("integrations.screen", "integrations.screen", "auto", _switch,
        "Mouse control (click, drag, scroll on the screen): auto (if /dev/uinput is writable), true or false"),
    Key("phone.enabled", "phone.enabled", "auto", _switch,
        "The phone remote's server (HTTPS, pinned): auto (when there is Tailscale or a private Wi-Fi/LAN address), true or false"),
    Key("phone.port", "phone.port", 8735, _number(1024, 65535, whole=True),
        "Port of the phone remote's server (on the Tailscale and Wi-Fi/LAN addresses): 1024 to 65535"),
    Key("phone.lan", "phone.lan", True, _boolean,
        "Let the phone reach the PC over the same Wi-Fi/LAN (private addresses only), not just Tailscale: true or false"),
    Key("browser.name", "browser.name", "auto", _name,
        "Browser for the browser tools: auto (a connected one, preferring your default browser), or chrome, chromium, brave, helium, edge, vivaldi"),
    Key("browser.profile", "browser.profile", "auto", _name,
        "Browser profile for the browser tools: auto (a connected one with the extension, preferring the last one used), or its name or folder (Default, Profile 1, ...)"),
    Key("browser.sockets", "browser.sockets", {}, _paths_by_name,
        "Extra folders where Open Browser Use hosts listen, by browser (auren finds /tmp/open-browser-use* and the ones your host scripts name by itself)"),
    Key("projects.folders", "projects.folders", [], _folders,
        "Folders that hold your projects; empty: the usual ones that exist (~/Projects, ~/Code, ~/src, ...)"),
    Key("agents.default", "agents.default", "auto", _name,
        "Coding agent for big jobs: auto (Omarchy's default agent, else the first installed), or codex, claude, opencode, ..."),
]


def _combo(v: Any) -> str:
    parts = [p.strip().lower() for p in str(v).split("+") if p.strip()]
    mods = {"ctrl", "control", "alt", "option", "opt", "shift", "cmd", "command"}
    if len(parts) < 2 or not all(p in mods for p in parts[:-1]) or parts[-1] in mods:
        raise ValueError("a shortcut like ctrl+alt+a: modifiers (ctrl, alt/option, shift, cmd) and one key")
    from .mac.hotkey import parse  # the key itself must be one the talk keys can listen for
    try:
        parse("+".join(parts))
    except ValueError:
        raise ValueError(f"no key called {parts[-1]!r}: a letter, digit, f1-f12, space, return, tab or the like") from None
    return "+".join(parts)


if sys.platform == "darwin":        # macOS only: on Omarchy the talk keys are Hyprland bindings, the terminal Omarchy's
    KEYS += [
        Key("keys.talk", "keys.talk", "ctrl+alt+a", _combo,
            "The talk key: start talking, press again to send (modifiers and one key, like ctrl+alt+a)"),
        Key("keys.talk_fresh", "keys.talk_fresh", "ctrl+alt+shift+a", _combo,
            "Start talking in a fresh conversation"),
        Key("desktop.terminal", "desktop.terminal", "auto", _name,
            "Terminal for herdr and agents: auto (Ghostty, else iTerm, else Terminal), or an app name"),
    ]
BY_PATH = {k.path: k for k in KEYS}
BY_FLAT = {k.flat: k for k in KEYS}

# Defaults that changed. A config.toml writes every value out, so one from before a change names the old
# default although the user never picked it: it's moved to the new default, once per change (the names
# done are kept in .config.migrated), so a user who sets the old value again afterwards keeps it.
DEFAULT_CHANGES = {
    "codex-luna": ("brain.codex_model", "gpt-6.1-sol"),     # 2026-10-21: the backup brain is GPT-6 Luna
    "phonon-speed": ("voice.speed", 1.05),                  # 2026-11-19: Phonon's own pace is 1.0
}
# Settings that are gone. An older config.toml may still have them: they're removed, not reported as unknown.
RETIRED = ("language", "voice.steps")                       # voice.steps: Supertonic's quality, 2026-11-19
SUPERTONIC_NAME = re.compile(r"[FM]\d")                     # F2, M3, ...: voices from before Phonon

HEADER = """Auren's settings. Edit them here or with `auren config set KEY VALUE`; the bar panel and
auren-ctl change some of them too (comments and order are kept)."""


def defaults() -> dict:
    return {k.flat: copy.deepcopy(k.default) for k in KEYS}


def _lookup(doc: dict, path: str) -> Any:
    node: Any = doc
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(path)
        node = node[part]
    return node


def _plain(value: Any) -> Any:
    return value.unwrap() if hasattr(value, "unwrap") else value


def _unknown(doc: dict, prefix: str = "") -> list[str]:
    out = []
    for name, value in doc.items():
        path = prefix + name
        if path in RETIRED:
            continue
        if isinstance(value, dict) and not any(k.path == path for k in KEYS):
            out += _unknown(value, path + ".")
        elif path not in BY_PATH:
            out.append(path)
    return out


def read(text: str) -> tuple[dict, list[str]]:
    """The settings in a config.toml (defaults for what's missing or wrong) and what was wrong."""
    try:
        doc = tomlkit.parse(text).unwrap()
    except tomlkit.exceptions.TOMLKitError as e:
        return defaults(), [f"config.toml can't be read ({e}): using the defaults"]
    values, problems = defaults(), []
    for k in KEYS:
        try:
            raw = _lookup(doc, k.path)
        except KeyError:
            continue
        try:
            values[k.flat] = k.check(raw)
        except ValueError as e:
            problems.append(f"{k.path} = {raw!r} should be {e}: using {k.default!r}")
    problems += [f"unknown setting {p}" for p in _unknown(doc)]
    return values, problems


def _item(value: Any) -> Any:
    """Tables are written inline (`sockets = { chrome = "..." }`), so they stay next to their comment."""
    if isinstance(value, dict):
        t = tomlkit.inline_table()
        t.update(value)
        return t
    return value


def _template(values: dict) -> tomlkit.TOMLDocument:
    doc = tomlkit.document()
    for line in HEADER.splitlines():
        doc.add(tomlkit.comment(line))
    doc.add(tomlkit.nl())
    tables: dict[str, Any] = {}
    for k in KEYS:
        section, _, name = k.path.rpartition(".")
        target = doc
        if section:
            if section not in tables:
                tables[section] = tomlkit.table()
                doc.add(section, tables[section])
            target = tables[section]
        target.add(tomlkit.comment(k.help))
        target.add(name, _item(values.get(k.flat, k.default)))
        if not section:
            target.add(tomlkit.nl())
    return doc


@contextlib.contextmanager
def _locked():
    """One writer at a time across processes (the daemon, auren config): each reads, changes and writes
    the file whole, so two at once would lose one's change."""
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE.with_name(".config.lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _write(doc: tomlkit.TOMLDocument) -> None:
    fd, tmp = tempfile.mkstemp(dir=CONFIG_FILE.parent, prefix=".config.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(tomlkit.dumps(doc))
        os.replace(tmp, CONFIG_FILE)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def ensure() -> None:
    """Create config.toml if missing; on older installs remove retired settings (RETIRED), move defaults
    that changed (DEFAULT_CHANGES) and replace a Supertonic voice name with the default voice."""
    with _locked():
        _ensure()


def _migrated() -> Path:
    return CONFIG_FILE.with_name(".config.migrated")


def _done() -> set[str]:
    try:
        return set(_migrated().read_text().split())
    except OSError:
        return set()


def _mark_done(names: Iterable[str]) -> None:
    _migrated().write_text("".join(f"{name}\n" for name in sorted(names)))


def _ensure() -> None:
    if CONFIG_FILE.exists():
        try:
            doc = tomlkit.parse(CONFIG_FILE.read_text())
        except (OSError, tomlkit.exceptions.TOMLKitError):
            return                    # leave unreadable files alone, as save() does
        changed = False
        for path in RETIRED:
            section, _, name = path.rpartition(".")
            table = doc.get(section) if section else doc
            if isinstance(table, dict) and name in table:
                del table[name]
                changed = True
        with contextlib.suppress(KeyError):
            old_voice = _plain(_lookup(doc, "voice.name"))
            if isinstance(old_voice, str) and SUPERTONIC_NAME.fullmatch(old_voice):
                _update(doc, {"voiceName": DEFAULT_VOICE})
                changed = True
                log.info("%s: the Supertonic voice %s is gone: using %s", CONFIG_FILE, old_voice, DEFAULT_VOICE)
        done = _done()
        todo = DEFAULT_CHANGES.keys() - done
        if "phonon-speed" in todo:     # once, with Phonon: a Supertonic speed past Phonon's range is clamped
            with contextlib.suppress(KeyError, TypeError, ValueError):
                speed, (_, low, high) = float(_plain(_lookup(doc, "voice.speed"))), TUNING["speed"]
                if not low <= speed <= high:
                    _update(doc, {"speed": min(high, max(low, speed))})
                    changed = True
                    log.info("%s: voice.speed %s is past Phonon's range: using %s", CONFIG_FILE, speed,
                             min(high, max(low, speed)))
        for name in todo:
            path, old = DEFAULT_CHANGES[name]
            try:
                value = _plain(_lookup(doc, path))
            except KeyError:
                continue
            if value == old:
                k = BY_PATH[path]
                _update(doc, {k.flat: k.default})
                changed = True
                log.info("%s: %s %s is now the default %s", CONFIG_FILE, path, old, k.default)
        if changed:
            _write(doc)
        if todo:
            _mark_done(done | todo)   # after the write: a failed one is tried again next time
        return
    values = defaults()
    if LEGACY.exists():
        try:
            old = json.loads(LEGACY.read_text())
        except (OSError, json.JSONDecodeError):
            old = {}
        for flat, raw in (old.items() if isinstance(old, dict) else ()):
            if (k := BY_FLAT.get(flat)) is not None:
                try:
                    values[flat] = k.check(raw)
                except ValueError:
                    pass
    _write(_template(values))
    _mark_done(DEFAULT_CHANGES)       # a new file already has the new defaults
    if LEGACY.exists():
        LEGACY.replace(LEGACY.with_name(LEGACY.name + ".bak"))
        log.info("moved %s into %s", LEGACY, CONFIG_FILE)


def load() -> dict:
    """The daemon's settings (flat), creating config.toml if needed. Problems are logged, never fatal."""
    ensure()
    try:
        text = CONFIG_FILE.read_text()
    except OSError as e:
        log.warning("can't read %s: %s", CONFIG_FILE, e)
        return defaults()
    values, problems = read(text)
    for p in problems:
        log.warning("%s: %s", CONFIG_FILE, p)
    return values


_current: tuple[tuple, dict] | None = None


def current() -> dict:
    """The settings now, re-read only when config.toml changes (for code that asks on every call)."""
    global _current
    try:
        st = CONFIG_FILE.stat()
    except OSError:
        return defaults()
    key = (str(CONFIG_FILE), st.st_mtime_ns, st.st_size)
    if _current is None or _current[0] != key:
        _current = (key, read(CONFIG_FILE.read_text())[0])
    return _current[1]


GLYPHS = {"cmd": "⌘", "shift": "⇧", "alt": "⌥", "ctrl": "⌃"}


def key_label(combo: str) -> str:
    """'ctrl+alt+a' -> '⌃⌥A', in the order macOS menus write modifiers."""
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    names = {"control": "ctrl", "option": "alt", "opt": "alt", "command": "cmd"}
    mods = {names.get(p, p) for p in parts[:-1]}
    return "".join(GLYPHS[m] for m in ("ctrl", "alt", "shift", "cmd") if m in mods) + (parts[-1].upper() if parts else "")


def fresh_key() -> str:
    """The keys for a fresh conversation, as the user knows them: Super+Shift+A (bound in Hyprland), or
    keys.talk_fresh on a Mac."""
    if sys.platform == "darwin":
        return key_label(str(current().get("keys.talk_fresh") or "ctrl+alt+shift+a"))
    return "Super+Shift+A"


def save(values: dict) -> bool:
    """Write these settings (flat) into config.toml, keeping everything else in the file. A file with a
    mistake in it is left alone (the user may be editing it): returns False, and nothing is saved."""
    with _locked():
        _ensure()
        try:
            doc = tomlkit.parse(CONFIG_FILE.read_text())
        except (OSError, tomlkit.exceptions.TOMLKitError) as e:
            log.warning("%s can't be read (%s): not saving %s until it's fixed", CONFIG_FILE, e, ", ".join(values))
            return False
        _update(doc, values)
        _write(doc)
    return True


def _update(doc: tomlkit.TOMLDocument, values: dict) -> None:
    for flat, value in values.items():
        k = BY_FLAT.get(flat)
        if k is None:
            continue
        section, _, name = k.path.rpartition(".")
        target = doc
        if section:
            if section not in doc:
                doc.add(section, tomlkit.table())
            target = doc[section]
        if _plain(target.get(name)) != value:
            target[name] = _item(value)


def _parse(raw: str) -> Any:
    """A table or list written as in config.toml: { chrome = "/tmp/x" }, ["~/work", "~/src"]. Plain text
    (one folder) is kept as it is."""
    if not raw.strip().startswith(("{", "[")):
        return raw
    try:
        return tomlkit.parse(f"value = {raw}")["value"].unwrap()
    except tomlkit.exceptions.TOMLKitError as e:
        raise ValueError(f"written as in config.toml ({e})") from None


def set_value(path: str, raw: str) -> Any:
    """Check and save one setting given as text; returns the value saved. Raises ValueError."""
    k = BY_PATH.get(path)
    if k is None:
        raise ValueError(f"unknown setting {path} (see: auren config)")
    try:
        value = k.check(_parse(raw) if isinstance(k.default, (dict, list)) else raw)
    except ValueError as e:
        raise ValueError(f"{path} should be {e}") from None
    if not save({k.flat: value}):
        raise ValueError(f"{CONFIG_FILE} has a mistake in it: fix it first (auren config edit)")
    return value


# --- auren config ----------------------------------------------------------------------------------

def _tell_daemon() -> str:
    from .ctl import send

    try:
        return send("reload", timeout=5)
    except OSError:
        return ""


def _show() -> int:
    ensure()
    values, problems = read(CONFIG_FILE.read_text())
    print(f"\033[2m{CONFIG_FILE}\033[0m")
    for k in KEYS:
        v = values[k.flat]
        shown = v if isinstance(v, (int, float)) and not isinstance(v, bool) else json.dumps(v)
        print(f"  {k.path} = {shown}" + ("" if v != k.default else "  \033[2m(default)\033[0m"))
    for p in problems:
        print(f"\033[33m! {p}\033[0m")
    return 1 if problems else 0


def main(args: list[str]) -> int:
    cmd = args[0] if args else "show"
    if cmd == "show" and len(args) <= 1:
        return _show()
    if cmd == "path" and len(args) == 1:
        print(CONFIG_FILE)
        return 0
    if cmd == "get" and len(args) == 2:
        if args[1] not in BY_PATH:
            print(f"unknown setting {args[1]}", file=sys.stderr)
            return 1
        print(load()[BY_PATH[args[1]].flat])
        return 0
    if cmd == "set" and len(args) >= 3:
        try:
            value = set_value(args[1], " ".join(args[2:]))
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        reply = _tell_daemon()
        print(f"{args[1]} = {json.dumps(value)}" + (f" ({reply})" if reply else " (used when Auren starts)"))
        return 0
    if cmd == "edit" and len(args) == 1:
        ensure()
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
        subprocess.run([*editor.split(), str(CONFIG_FILE)])
        code = _show()
        if reply := _tell_daemon():
            print(reply)
        return code
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2
