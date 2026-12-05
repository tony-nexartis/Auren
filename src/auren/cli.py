"""auren on the command line.

  auren daemon                # the voice daemon (the auren systemd service runs this)
  auren setup                 # set Auren up for you: talk keys, bar plugin, API key, voice, services
  auren doctor                # what works on this machine, and how to fix what doesn't
  auren config                # settings (~/.config/auren/config.toml): show, get, set, edit
  auren voice-model           # download the voice model and its four voices (auren setup runs this)
  auren phone pair            # pair the phone app (also: auren phone devices, auren phone revoke <id>)
  auren update                # check for a newer version, and install it if you say so
  auren browser               # the browser tools: status, setup, which browser to use
  auren chat                  # type requests, see tool calls and the reply
  auren ask "open whatsapp"   # one request

Run with nothing after it, `auren` sets Auren up the first time, then shows this help.

macOS only:
  auren open                  # start Auren and show its setup, or the Auren window once set up (opening Auren.app)
  auren app install|uninstall # Auren.app in ~/Applications (install-macos.sh builds it)
  auren mascot                # the mascot and the menu bar icon (the com.auren.mascot launch agent runs this)
  auren service install|start|stop|restart|status   # the launch agents (install-macos.sh sets them up)
  auren permissions           # ask for the Microphone, Accessibility and Screen Recording permissions
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from .brain import Brain, BrainError, CodexBrain, UsageLimit

DIM, BOLD, RED, END = "\033[2m", "\033[1m", "\033[31m", "\033[0m"


def _short(value, n: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n] + "…"


def handle(brain, text: str, replied=lambda text: None) -> None:
    try:
        for ev in brain.ask(text):
            if ev[0] == "tool":
                print(f"{DIM}  → {ev[1]}({_short(ev[2], 120)}){END}")
            elif ev[0] == "result":
                print(f"{DIM}    ← {_short(ev[2])}{END}")
            elif ev[0] == "switch":
                print(f"{RED}  {ev[1]}{END}")
            elif ev[0] == "say":
                print(f"{BOLD}Auren: {ev[1]}{END}")
                replied(ev[1])
            elif ev[0] == "done":
                info = ev[1]
                print(f"{DIM}  ({info['seconds']}s" + (f", context {info['context_tokens']} tokens" if info.get('context_tokens') else "")
                      + (f", {info['brain']}" if info.get('brain') else "") + f"){END}")
    except UsageLimit as e:
        print(f"{RED}usage limit reached on the backup brain too ({e}).{END}")
    except BrainError as e:
        print(f"{RED}brain error: {e}{END}")


def _permissions() -> int:
    """Have the daemon ask macOS for its permissions (the dialogs then name it, not this terminal)."""
    from .ctl import send
    try:
        print(send("permissions", timeout=30))
    except (FileNotFoundError, ConnectionRefusedError):
        print("Auren isn't running: start it with `auren service start`, then run this again")
        return 1
    print("Turn Auren on in each Settings page that opened, then run `auren service restart`.")
    return 0


def _voice_load() -> None:
    """A running daemon that has no voice yet speaks with it now, without a restart."""
    from .ctl import send
    try:
        if send("voice-load", timeout=5) == "loading the voice":
            print("Auren speaks with it in a moment.")
    except OSError:                 # not running (it loads the voice when it starts), or it didn't answer
        pass


def _app(args: list[str]) -> int:
    from .mac import app
    what = args[0] if args else "status"
    if what == "install":
        try:
            built = app.install(force="--force" in args)
        except app.AppError as e:
            print(f"auren app: {e}", file=sys.stderr)
            return 1
        print(f"{'built' if built else 'up to date:'} {app.APP}")
        return 0
    if what == "uninstall":
        from .mac import service
        app.uninstall()
        for name in service.LABELS:      # the agents named the app's executable: back to the venv's auren
            if service.plist_path(name).exists():
                service.install(name, service.installed_path(name))
                if service.loaded(name):
                    service.restart(name)
        return 0
    if what == "status":
        print(f"{app.APP}: " + ("up to date" if app.current() else "out of date" if app.installed() else "not installed"))
        return 0
    print("auren app install [--force]|uninstall|status")
    return 2


def _service(args: list[str]) -> int:
    from .mac import service
    what = args[0] if args else "status"
    unknown = [n for n in args[1:] if n not in service.LABELS]
    if unknown:
        print(f"auren service: no service called {', '.join(unknown)} (they're {' and '.join(service.LABELS)})",
              file=sys.stderr)
        return 2
    names = args[1:] or list(service.LABELS)
    if what == "install":
        for n in names:
            print("wrote", service.install(n, os.environ.get("AUREN_PATH")))
        return 0
    if what in ("start", "stop", "restart"):
        ok = all(getattr(service, what)(n) for n in names)
        return 0 if ok else 1
    if what == "status":
        for n in names:
            state = "running" if service.running(n) else "loaded" if service.loaded(n) else \
                "installed" if service.plist_path(n).exists() else "not installed"
            print(f"{service.LABELS[n]}: {state}")
        return 0
    if what == "uninstall":
        for n in names:
            service.uninstall(n)
        return 0
    print("auren service install|start|stop|restart|status|uninstall [daemon|mascot]")
    return 2


def main() -> None:
    p = argparse.ArgumentParser(prog="auren", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    if len(sys.argv) == 1:                   # `auren` alone: set up the first time (what pacman says to run)
        from . import config, setup
        if config.PACKAGED and not setup.done():
            return setup.main([])
        if sys.platform != "darwin" and not config.PACKAGED and (config.PACKAGE_BIN / "auren").exists():
            # an install.sh copy hides the package's
            print(f"This is the install.sh copy of Auren. To use the package instead, run: "
                  f"{config.PACKAGE_BIN / 'auren'} setup\n")
        p.print_help()
        return 0
    if sys.argv[1] == "setup":               # its own flags and --help
        if sys.platform == "darwin":         # the Mac's setup is Auren.app's setup window
            print("On macOS, Auren sets up in its setup window: opening it (also: open Auren.app, "
                  "or Set up Auren… in the menu bar)")
            from .mac.app import open_app
            return open_app()
        from .setup import main as setup_main
        return setup_main(sys.argv[2:])
    if sys.argv[1] == "with-display":        # the mascot's service (display.py)
        from .display import main as display_main
        return display_main(sys.argv[2:])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup", add_help=False)
    sub.add_parser("chat")
    sub.add_parser("doctor")
    sub.add_parser("config").add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("voice-model")
    sub.add_parser("vocab").add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("update").add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("browser", add_help=False).add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("phone", add_help=False).add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("mascot")
    sub.add_parser("open")
    sub.add_parser("app").add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("permissions")
    sub.add_parser("service").add_argument("args", nargs=argparse.REMAINDER)
    dmn = sub.add_parser("daemon")
    dmn.add_argument("--quiet", action="store_true", help="no voice; replies shown on the OSD")
    ask = sub.add_parser("ask")
    ask.add_argument("text", nargs="+")
    for sp in (sub.choices["chat"], sub.choices["ask"]):
        sp.add_argument("--model", help="Claude's model (default: brain.claude_model in config.toml)")
        sp.add_argument("--no-think", action="store_true")
        sp.add_argument("--effort", choices=Brain.EFFORTS, help="Claude's effort (default: brain.effort)")
        sp.add_argument("--backup", action="store_true", help="use the backup brain (Codex) directly")
    a = p.parse_args()
    if a.cmd == "daemon":
        from .display import wait
        code = wait()                        # under systemd, the session's display may not be here yet
        if code is not None:
            return code
        from .daemon import main as daemon_main
        return daemon_main(speak=not a.quiet)
    if a.cmd in ("mascot", "permissions", "service", "open", "app"):
        if sys.platform != "darwin":
            print(f"auren {a.cmd} is for macOS; on Omarchy the mascot, permissions and services are set up by auren setup")
            return 2
        if a.cmd == "mascot":
            from .mac.mascot import main as mascot_main
            return mascot_main()
        if a.cmd == "permissions":
            return _permissions()
        if a.cmd == "open":
            from .mac.app import open_app
            return open_app()
        if a.cmd == "app":
            return _app(a.args)
        return _service(a.args)
    if a.cmd == "doctor":
        from .doctor import main as doctor_main
        return doctor_main()
    if a.cmd == "config":
        from .settings import main as config_main
        return config_main(a.args)
    if a.cmd == "vocab":
        from .vocab import main as vocab_main
        return vocab_main(a.args)
    if a.cmd == "browser":
        from .browser_cli import main as browser_main
        return browser_main(a.args)
    if a.cmd == "phone":
        from .phone import main as phone_main
        return phone_main(a.args)
    if a.cmd == "update":
        from .update import main as update_main
        return update_main(a.args)
    if a.cmd == "voice-model":
        from .voice import VoiceModelMissing, download_model
        try:
            print("voice model:", download_model())
        except VoiceModelMissing as e:
            print(f"{RED}{e}{END}")
            return 1
        _voice_load()
        return 0
    # This process runs its own tool runtime and session: confirmations and turns are its own.
    from .config import RUNTIME_DIR
    from .tools import Runtime
    session = f"chat-{os.getpid()}"
    runtime = Runtime(RUNTIME_DIR / f"tools-{os.getpid()}.sock")
    runtime.start()
    from .settings import load
    s = load()
    runtime.set_level(s["safety"])
    if a.backup:
        brain = CodexBrain(runtime, session, model=s["brain.codex_model"], effort=s["brain.codex_effort"])
    else:
        brain = Brain(runtime, session, mode=s["brain"], effort=a.effort or s["effort"],
                      claude_model=a.model or s["brain.claude_model"], codex_model=s["brain.codex_model"],
                      codex_effort=s["brain.codex_effort"],
                      omarchy_model=a.model or s["brain.omarchy_model"], think=not a.no_think)
    try:
        if a.cmd == "ask":
            runtime.new_turn(session, said=" ".join(a.text))
            handle(brain, " ".join(a.text), lambda t: runtime.replied(session, t))
        else:
            print(f"{DIM}auren chat: type a request (Ctrl-D to quit){END}")
            while True:
                try:
                    text = input("you: ").strip()
                except EOFError:
                    break
                if text:
                    runtime.new_turn(session, said=text)
                    handle(brain, text, lambda t: runtime.replied(session, t))
    finally:
        brain.stop()
        runtime.stop()


if __name__ == "__main__":
    sys.exit(main())
