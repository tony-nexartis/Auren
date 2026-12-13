"""auren doctor: what works on this machine, what doesn't, and how to fix it.

Checks run read-only and fast. Commands are looked up twice: in this shell's PATH and in the PATH
of the systemd user session the daemon runs in (tools installed by version managers such as mise
are often only in the first).
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import config
from .config import CONFIG_DIR, DATA_HOME, secret

OK, WARN, FAIL = "ok", "warn", "fail"
HYPRLAND_MIN = (0, 56)        # Hyprland's Lua dispatchers (hl.dsp.*), which the window tools use


@dataclass
class Check:
    group: str
    name: str
    status: str
    detail: str = ""
    fix: str = ""


def _run(cmd: list[str], timeout: float = 5, env: dict | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout or p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def service_path() -> str | None:
    """PATH as the systemd user services see it."""
    code, out = _run(["systemctl", "--user", "show-environment"])
    if code:
        return None
    for line in out.splitlines():
        if line.startswith("PATH="):
            return line[5:]
    return None


def _command(group: str, cmd: str, why: str, svc_path: str | None, required: bool = True, fix: str = "") -> Check:
    here = shutil.which(cmd)
    bad = FAIL if required else WARN
    if not here:
        return Check(group, cmd, bad, f"not installed ({why})", fix or f"install {cmd}")
    if svc_path is not None and not shutil.which(cmd, path=svc_path):
        return Check(group, cmd, bad, f"found at {here}, but not in the PATH systemd services get",
                     "link it into ~/.local/bin, or run: systemctl --user import-environment PATH")
    return Check(group, cmd, OK, here)


def _version(text: str) -> tuple[int, ...]:
    parts = []
    for p in text.lstrip("v").split("."):
        digits = "".join(c for c in p if c.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


# Hyprland's modmask bits, in the order key names are written (Super+Ctrl+Alt+A)
MODS = ((64, "Super"), (1, "Shift"), (4, "Ctrl"), (8, "Alt"))
TALK_KEYS = {"talk": "Super+A", "talk-fresh": "Super+Shift+A"}           # what auren setup adds
SPARE_KEYS = {"talk": "Super+Alt+A", "talk-fresh": "Super+Ctrl+Alt+A"}    # its alternative, free on Omarchy 4.5
NO_TALK = "no binding named \"Auren: talk …\" (doctor finds Auren's keys by the names auren setup gives them)"
NO_TALK_FIX = "run auren setup again to add them, or add the lines it prints to ~/.config/hypr/bindings.lua"


def _key_name(b: dict) -> str:
    key = b.get("key") or f"code:{b.get('keycode', 0)}"
    return "+".join([name for bit, name in MODS if b.get("modmask", 0) & bit] + [key.upper() if len(key) == 1 else key])


def talk_keys(binds: list[dict]) -> list[Check]:
    """The keys that run auren-ctl talk and talk-fresh, found by the descriptions auren setup gives
    them ("Auren: talk ..."): Hyprland reports Lua binds as __lua, without their command. A key that
    also runs another binding warns: Hyprland runs both (Omarchy 4.5 put Select all on Super+A)."""
    g = "Install"
    ours = [b for b in binds if (b.get("description") or "").startswith("Auren: talk")]
    if not ours:
        return [Check(g, "talk key", WARN, NO_TALK, NO_TALK_FIX)]
    out = []
    for which in ("talk", "talk-fresh"):
        mine = [b for b in ours if ("fresh" in b["description"]) == (which == "talk-fresh") and not b.get("release")]
        if not mine:
            if which == "talk":
                out.append(Check(g, "talk key", WARN, NO_TALK, NO_TALK_FIX))
            continue
        b = mine[0]
        name = _key_name(b)
        same = [o for o in binds if o not in ours and _key_name(o) == name
                and o.get("submap", "") == b.get("submap", "") and bool(o.get("release")) == bool(b.get("release"))]
        label = "talk key" if which == "talk" else "fresh-conversation key"
        if same:
            others = ", ".join(f'"{o.get("description") or o.get("dispatcher", "?")}"' for o in same)
            hypr = name.upper().replace("+", " + ")
            fix = f'add hl.unbind("{hypr}") above Auren\'s binding in ~/.config/hypr/bindings.lua'
            if name != SPARE_KEYS[which]:
                fix += f", or move Auren to {SPARE_KEYS[which]}"
            out.append(Check(g, label, WARN, f"{name} also runs {others}: both happen on each press", fix))
        else:
            known = name in (TALK_KEYS[which], SPARE_KEYS[which])
            out.append(Check(g, label, OK, name if known else f"{name} (the docs say {TALK_KEYS[which]})"))
    return out


def checks() -> list[Check]:
    if sys.platform == "darwin":
        from .mac.doctor import checks as mac_checks
        return mac_checks()
    out: list[Check] = []
    svc = service_path()
    if svc is None:
        out.append(Check("Session", "systemd user session", WARN, "systemctl --user didn't answer"))

    # --- desktop ---------------------------------------------------------------------------------
    g = "Desktop"
    code, ver = _run(["omarchy", "version"])
    out.append(Check(g, "Omarchy", OK, ver) if code == 0 and ver else
               Check(g, "Omarchy", FAIL, "not found: Auren is made for Omarchy", "https://omarchy.org"))
    code, raw = _run(["hyprctl", "version", "-j"])
    try:
        hv = json.loads(raw).get("version", "") if code == 0 else ""
    except json.JSONDecodeError:
        hv = ""
    if not hv:
        out.append(Check(g, "Hyprland", FAIL, "hyprctl didn't answer", "run this inside your Hyprland session"))
    elif _version(hv) < HYPRLAND_MIN:
        out.append(Check(g, "Hyprland", FAIL, f"{hv}: Auren needs {'.'.join(map(str, HYPRLAND_MIN))} or newer",
                         "update Omarchy (omarchy update)"))
    else:
        out.append(Check(g, "Hyprland", OK, hv))
    for cmd, why in (("wtype", "typing"), ("wl-copy", "pasting typed text"), ("grim", "screenshots"), ("xdg-settings", "default browser"),
                     ("qs", "the mascot")):
        out.append(_command(g, cmd, why, svc))

    # --- audio and speech ------------------------------------------------------------------------------
    g = "Audio"
    for cmd, why in (("pw-record", "the microphone"), ("pw-cat", "the voice"), ("wpctl", "volume")):
        out.append(_command(g, cmd, why, svc))
    code, mic = _run(["wpctl", "inspect", "@DEFAULT_AUDIO_SOURCE@"])
    name = next((ln.split("=", 1)[1].strip().strip('"') for ln in mic.splitlines() if "node.description" in ln), "")
    out.append(Check(g, "microphone", OK, name or "default source") if code == 0 else
               Check(g, "microphone", FAIL, "no default microphone", "pick one in Omarchy's audio settings"))
    out += _shared(svc)
    out += phone_checks()

    # --- install ----------------------------------------------------------------------------------
    g = "Install"
    ctl = DATA_HOME / "bin/auren-ctl"
    out.append(Check(g, "auren-ctl", OK, str(ctl)) if os.access(ctl, os.X_OK) else
               Check(g, "auren-ctl", FAIL, f"{ctl} missing", "auren setup"))
    code, raw = _run(["hyprctl", "binds", "-j"])
    try:
        binds = json.loads(raw) if code == 0 else None
    except json.JSONDecodeError:
        binds = None
    if isinstance(binds, list):          # no Hyprland: the Desktop group already says so
        out += talk_keys(binds)
    out += units()
    return out


def units() -> list[Check]:
    """Auren's two services: installed (by install.sh in your config, or by the package in /usr), their
    program there, running. A package install with an install.sh unit left over runs the old program."""
    g = "Install"
    out = []
    own = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"
    for unit in ("auren", "auren-mascot"):
        f = next((d / f"{unit}.service" for d in (own, config.PACKAGE_UNITS) if (d / f"{unit}.service").exists()), None)
        if f is None:
            out.append(Check(g, unit, FAIL, "service not installed", config.REINSTALL))
            continue
        exe = next((ln.split("=", 1)[1].split()[0] for ln in f.read_text().splitlines() if ln.startswith("ExecStart=")), "")
        state = _run(["systemctl", "--user", "is-active", unit])[1] or "unknown"
        if config.PACKAGED and f.parent == own:
            out.append(Check(g, unit, WARN, f"{f} (from install.sh) overrides the package's service",
                             "auren setup (it replaces the install.sh copy)"))
        elif exe and not os.access(exe, os.X_OK):
            out.append(Check(g, unit, FAIL, f"its program {exe} is missing", config.REINSTALL))
        else:
            out.append(Check(g, unit, OK if state == "active" else WARN, state,
                             "" if state == "active" else f"systemctl --user start {unit}"))
    return out


def _shared(svc: str | None, mac: bool = False) -> list[Check]:
    """The checks that are the same on Omarchy and macOS: the speech key, the voice, the brains, the
    optional integrations."""
    out: list[Check] = []
    # --- audio and speech (shared) ---
    g = "Audio"
    from .ears import resolve_ears_backend
    from .settings import load as load_settings
    stt_mode = load_settings().get("listen.backend", "auto")
    stt_backend = resolve_ears_backend(stt_mode)
    has_key = bool(secret("ASSEMBLYAI_API_KEY"))
    if stt_backend == "superwhisper" and shutil.which("superwhisper"):
        out.append(Check(g, "speech-to-text", OK, f"Superwhisper ({shutil.which('superwhisper')})"))
    elif has_key:
        out.append(Check(g, "speech-to-text key", OK, "AssemblyAI"))
    else:
        stt_fix = (f"add ASSEMBLYAI_API_KEY=… to {CONFIG_DIR / 'secrets.env'}" if mac
                   else f"install Superwhisper (omarchy install dictation superwhisper) or add ASSEMBLYAI_API_KEY=… to {CONFIG_DIR / 'secrets.env'}")
        out.append(Check(g, "speech-to-text key", FAIL, "no AssemblyAI key" if mac else "no Superwhisper or AssemblyAI key",
                         stt_fix))
    try:
        from .voice import VOICES, missing
        lost = missing()
        out.append(Check(g, "voice model", OK, f"Phonon 31m, {', '.join(VOICES)}") if not lost else
                   Check(g, "voice model", WARN, "not downloaded: replies will be text only", "auren voice-model")
                   if "model" in lost else
                   Check(g, "voice model", WARN, f"voices not downloaded yet: {', '.join(lost)}", "auren voice-model"))
    except ImportError as e:
        out.append(Check(g, "voice model", WARN, f"voice library missing ({e})", config.REINSTALL))

    # --- brain -------------------------------------------------------------------------------------
    g = "Brain"
    from .brain.acp import ACP_HARNESSES, omarchy_default_agent
    default_agent = "" if mac else omarchy_default_agent()
    acp_ok = False
    if not mac and default_agent in ACP_HARNESSES:
        acp_chk = _command(g, default_agent, "Omarchy default agent (ACP)", svc, required=False,
                           fix=f"omarchy install ai cli {default_agent}")
        out.append(acp_chk)
        acp_ok = acp_chk.status == OK
    elif any(shutil.which(h) for h in ACP_HARNESSES):
        h = next(h for h in ACP_HARNESSES if shutil.which(h))
        acp_chk = _command(g, h, "ACP agent" if mac else "Omarchy ACP agent", svc, required=False)
        out.append(acp_chk)
        acp_ok = acp_chk.status == OK
    claude = _command(g, "claude", "Claude Code", svc, required=False,
                      fix="install Claude Code and log in (claude)")
    codex = _command(g, "codex", "Codex", svc, required=False, fix="install Codex and log in (codex)")
    if not acp_ok:
        out += [claude, codex]
    else:
        if claude.status == OK:
            out.append(claude)
        if codex.status == OK:
            out.append(codex)
    if not acp_ok and claude.status != OK and codex.status != OK:
        brain_fix = "install Claude Code, Codex, or an ACP agent CLI" if mac else "install one with: omarchy install ai cli agy"
        out.append(Check(g, "a brain", FAIL, "no supported agent CLI (agy, opencode, claude, or codex) can run",
                         brain_fix))

    # --- optional integrations ------------------------------------------------------------------------
    from . import integrations
    from .hands import obu

    g = "Optional"
    fixes = {"herdr": "https://herdr.dev, or turn it off: auren config set integrations.herdr false",
             "browser": "auren browser setup, or turn it off: auren config set integrations.browser false",
             "screen": ("auren permissions, then turn Auren on under Privacy & Security → Accessibility" if mac
                        else "add a udev rule giving your user access to /dev/uinput (see README)")}
    for name, i in integrations.INTEGRATIONS.items():
        if name == "phone":
            continue                     # its own group (phone_checks)
        if mac and name == "screen":        # its Accessibility check runs here, in the terminal: the Permissions
            continue                        # section has the daemon's own
        st, why = integrations.state(name)
        if st == "off":
            out.append(Check(g, i.what, OK, "turned off"))
        elif st == "missing":
            wanted = integrations.settings()[i.setting] is True
            left = ("its tools offer to set it up" if i.offer_unset and integrations._can_set_up(name)
                    else "its tools are left out")
            out.append(Check(g, i.what, FAIL if wanted else WARN, f"{why}: {left}", fixes[name]))
        elif name == "herdr" and _run(["herdr", "workspace", "list"])[0] != 0:
            out.append(Check(g, i.what, WARN, "installed but not running",
                             "open it: run herdr in a terminal" if mac else "open it: omarchy-launch-terminal herdr"))
        elif name == "browser":
            target = obu.choose()
            binary = obu.cli() or ""
            if binary != str(obu.own_binary()) and svc is not None and not shutil.which(Path(binary).name, path=svc):
                out.append(Check(g, i.what, WARN, f"{binary} isn't in the PATH Auren's services get",
                                 "auren browser setup (installs Auren's own copy)"))
            else:
                out.append(Check(g, i.what, OK, target.label() + (" (connected)" if target.conn else
                                 " (not connected: it opens when needed)")))
        else:
            out.append(Check(g, i.what, OK, "on"))
    agent = integrations.default_agent()
    out.append(Check(g, "default coding agent", OK if integrations.agent_installed(agent) else WARN, agent,
                     "" if integrations.agent_installed(agent) else f"install {agent}, or: auren config set agents.default <agent>"))
    from .profile.collect import project_folders
    folders = project_folders()
    out.append(Check(g, "project folders", OK if folders else WARN,
                     ", ".join(str(f).replace(str(Path.home()), "~") for f in folders) or "none found",
                     "" if folders else 'auren config set projects.folders "~/where/they/are"'))

    return out


def phone_checks() -> list[Check]:
    """The phone remote: off by config, its two paths (Tailscale, the same Wi-Fi/LAN), each address the server
    listens on, and the phones. One missing path is a warning, not a failure: the other still works."""
    from . import phone
    from .settings import current as settings
    g = "Phone"
    mac = sys.platform == "darwin"
    conf = settings()
    if conf["phone.enabled"] is False:
        return [Check(g, "phone remote", OK, "turned off")]
    wanted = conf["phone.enabled"] is True
    lan = conf.get("phone.lan", True) is not False
    out = []
    addrs, missing = phone.addresses(lan)
    ts = next((ip for ip, via in addrs if via == "tailscale"), None)
    why_ts = missing.get("tailscale", "")
    out.append(Check(g, "Tailscale", OK, ts) if ts else Check(
        g, "Tailscale", WARN, f"{why_ts}: the phone works only on the same Wi-Fi"
        + ("" if "installed" in why_ts or phone.known_tailscale() else " for now (phones learn the Tailscale address"
           " the next time they connect after it's on)"),
        ("install Tailscale (tailscale.com/download/mac, or the App Store) and turn it on" if mac else
         "install Tailscale (omarchy install tailscale) and run: tailscale up") if "installed" in why_ts
        else phone.tailscale_up()))
    lan_ips = [ip for ip, via in addrs if via == "lan"]
    if not lan:
        out.append(Check(g, "Wi-Fi/LAN", OK, "off (phone.lan = false): Tailscale only"))
    else:
        out.append(Check(g, "Wi-Fi/LAN", OK, ", ".join(lan_ips)) if lan_ips else Check(
            g, "Wi-Fi/LAN", WARN, f"{missing.get('lan', 'none')}: the phone works only over Tailscale", ""))
    if not addrs:
        out.append(Check(g, "phone server", FAIL if wanted else WARN, "nowhere to listen: no Tailscale and no Wi-Fi/LAN",
                         f"{phone.tailscale_up()}, or join a Wi-Fi network"))
    st = phone.status()
    if mac:
        from .mac import service
        daemon_up = service.running("daemon") or st.get("pid")
        restart, start = "auren service restart", "auren service start"
    else:
        daemon_up = _run(["systemctl", "--user", "is-active", "auren"])[1] == "active" or st.get("pid")
        restart, start = "systemctl --user restart auren", "systemctl --user start auren"
    if st.get("on"):
        for a in st.get("addrs") or []:
            path = "Tailscale" if a.get("via") == "tailscale" else "Wi-Fi/LAN"
            out.append(Check(g, f"listening on {a['ip']}", OK, f"port {st['port']}, HTTPS ({path})")
                       if a.get("ok") else Check(g, f"listening on {a['ip']}", WARN, a.get("why", ""), "set phone.port"))
        if st.get("fp"):
            out.append(Check(g, "certificate", OK, f"self-signed, pinned by the app (SHA-256 {st['fp'][:16]}…)"))
    elif st.get("idle") and not phone.devices():
        out.append(Check(g, "phone server", OK, "not listening until a phone is paired (pairing one starts it)"))
    elif addrs:
        out.append(Check(g, "phone server", WARN, st.get("why") or "the Auren daemon isn't running",
                         restart if daemon_up else start))
    if mac:
        from .mac.doctor import firewall_check as mac_firewall
        fw = mac_firewall(int(conf.get("phone.port") or 8735)) if addrs else None
    else:
        fw = firewall_check(int(conf.get("phone.port") or 8735), phone.lan_networks(lan_ips), bool(ts)) \
            if addrs else None
    if fw:
        out.append(fw)
    paired = phone.devices()
    out.append(Check(g, "paired phones", OK if paired else WARN,
                     ", ".join(f"{d['name']} ({d['id']})" for d in paired) or "none: send_to_phone is left out",
                     "" if paired else "menu bar icon → Phone… → Pair a phone, or auren phone pair" if mac
                     else "auren phone pair"))
    return out


UFW_RULES = Path("/etc/ufw/user.rules")


def firewall_check(port: int, lan_nets: list[str], tailscale: bool) -> Check | None:
    """Omarchy turns ufw on, and ufw drops incoming connections, so a phone can't reach the server until the port
    is allowed. `lan_nets`: the subnets the server listens on (phone.lan_networks). None when ufw isn't running."""
    try:
        gaps = ufw_gaps(port, lan_nets, tailscale)
    except OSError as e:
        return Check("Phone", "firewall", WARN, f"ufw is on, but its rules couldn't be read ({e.strerror or e})",
                     "sudo ufw status")
    if gaps is None:
        return None
    if not gaps["blocked"]:
        return Check("Phone", "firewall", OK, f"ufw allows port {port}")
    fix = []
    if gaps["cmds"]:
        fix.append("auren phone allow, or: " + "; ".join("sudo " + shlex.join(c) for c in gaps["cmds"]))
    if gaps["denied"]:
        fix.append(f"a ufw deny rule comes first over {' and '.join(gaps['denied'])}: find it with"
                   " sudo ufw status numbered, and delete it")
    return Check("Phone", "firewall", WARN, f"ufw blocks port {port} over {' and '.join(gaps['blocked'])}: the"
                 " phone can't reach this PC that way", "; ".join(fix))


TAILNET = ipaddress.ip_network("100.64.0.0/10")


def _ports(spec: str) -> list[tuple[int, int]]:
    """iptables' --dport(s): "8735", "8000,8735", "8700:8800" -> inclusive ranges."""
    out = []
    for part in spec.split(","):
        a, _, b = part.partition(":")
        with contextlib.suppress(ValueError):
            out.append((int(a), int(b or a)))
    return out


def _decides(source, path, allow: bool) -> bool:
    """Does a rule from `source` (None: anywhere) decide `path`: an allow for all of it, a deny for any of it?"""
    if source is None:
        return True
    if source.version != path.version:
        return False
    return path.subnet_of(source) if allow else path.overlaps(source)


def ufw_gaps(port: int, lan_nets: list[str], tailscale: bool) -> dict | None:
    """Where ufw keeps phones out of `port`: {"blocked": the paths ("Wi-Fi/LAN", "Tailscale"), "denied": those of
    them a deny rule blocks (an allow added after it wouldn't count), "cmds": the ufw commands that open just this
    port on the other blocked ones}. None when ufw isn't running; OSError when it is but its rules can't be read
    (they're world-readable, so this needs no root)."""
    try:
        rules = UFW_RULES.read_text()
    except FileNotFoundError:
        return None
    except OSError:
        if _run(["systemctl", "is-active", "ufw"])[1] != "active":
            return None
        raise
    if _run(["systemctl", "is-active", "ufw"])[1] != "active":
        return None
    # ufw takes the first rule that matches, so each path is decided by the first rule that lets in all of it
    # (an allow) or keeps out any of it (a deny). Each LAN subnet separately: a rule for another subnet, or for
    # part of this one, doesn't open it. Tailscale's own firewall rules (on unless tailscale up
    # --netfilter-mode=off/nodivert) let everything on tailscale0 in, before ufw sees it.
    nets = {ipaddress.ip_network(n, strict=False): None for n in lan_nets}     # None: no rule decided it yet
    ts = None if tailscale and not _tailscale_lets_in() else True
    for line in rules.splitlines():
        target = re.search(r"-j (ACCEPT|DROP|REJECT)\b", line)
        if not line.startswith("-A ufw-user-input") or not target:
            continue
        allow = target[1] == "ACCEPT"
        dport = re.search(r"--dports? (\S+)", line)
        if dport and not any(a <= port <= b for a, b in _ports(dport[1])):
            continue
        proto = re.search(r"-p (\S+)", line)
        # An allow narrowed to one destination address or a source port isn't counted; a deny is, to be safe.
        if proto and proto[1] not in ("tcp", "all") or allow and re.search(r"-d \S|--sports? ", line):
            continue
        dev = re.search(r"-i (\S+)", line)
        src = re.search(r"-s (\S+)", line)
        try:
            net = ipaddress.ip_network(src[1], strict=False) if src else None
        except ValueError:
            continue
        if ts is None and (not dev or dev[1] == "tailscale0") and _decides(net, TAILNET, allow):
            ts = allow
        for n in nets:
            # An allow on another interface isn't counted (it might not be this one); a deny is, to be safe.
            if nets[n] is None and (not dev or not allow and dev[1] != "tailscale0") and _decides(net, n, allow):
                nets[n] = allow
    cmds = [["ufw", "allow", "from", str(n), "to", "any", "port", str(port), "proto", "tcp", "comment", "auren phone"]
            for n, ok in nets.items() if ok is None]
    if ts is None:
        cmds.append(["ufw", "allow", "in", "on", "tailscale0", "from", str(TAILNET), "to", "any", "port", str(port),
                     "proto", "tcp", "comment", "auren phone"])
    paths = (("Wi-Fi/LAN", list(nets.values())), ("Tailscale", [ts]))
    return {"blocked": [p for p, oks in paths if any(ok is not True for ok in oks)],
            "denied": [p for p, oks in paths if False in oks], "cmds": cmds}


def _tailscale_lets_in() -> bool:
    """Does Tailscale's own firewall rule (ts-input: accept all on tailscale0) run ahead of ufw's?"""
    from . import phone
    cmd = [phone.tailscale_cli() or "tailscale", "debug", "prefs"]
    env = phone.tailscale_env()            # the Mac app's binary is the CLI only with TAILSCALE_BE_CLI=1
    code, out = _run(cmd, env=env) if env else _run(cmd)
    try:
        return code == 0 and json.loads(out).get("NetfilterMode") == 2      # 2: on (1: nodivert, 0: off)
    except (ValueError, AttributeError):
        return False


SYMBOL = {OK: "\033[32m✓\033[0m", WARN: "\033[33m!\033[0m", FAIL: "\033[31m✗\033[0m"}


def main() -> int:
    results = checks()
    group = None
    for c in results:
        if c.group != group:
            group = c.group
            print(f"\033[1m{group}\033[0m")
        print(f"  {SYMBOL[c.status]} {c.name}" + (f": {c.detail}" if c.detail else ""))
        if c.fix and c.status != OK:
            print(f"      fix: {c.fix}")
    failed = sum(c.status == FAIL for c in results)
    print(f"\n{failed} problem(s)" if failed else "\nAuren can run here.")
    return 1 if failed else 0
