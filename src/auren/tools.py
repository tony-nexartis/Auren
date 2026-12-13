"""The tool runtime: every tool the brain can call, and the state they share.

It runs inside the daemon (or `auren chat`) for as long as that runs, and serves tool calls on a Unix
socket. The brains reach it through a thin MCP adapter (auren.server) that they start themselves, so
Claude, Codex and any later brain share one browser tab, one screenshot and one set of confirmations.

    {"session": "daemon", "tool": "launch_app", "args": {"app": "firefox"}}      one line in
    {"content": [{"type": "text", "text": "..."}]}                                 one line out

Sessions keep turns apart: the daemon is one, each `auren chat` another. The caller starts a turn
for every user message (`new_turn`), which is what makes a confirmation from an earlier message
redeemable. `cancel` refuses further tool calls until the next message. `acted` says whether
something that shouldn't be repeated has run in this turn (then a backup brain mustn't start over).

Every tool returns plain text (or JSON text). Errors come back as text starting with "error:" so the
brain can tell the user what went wrong. Risky tools go through auren.safety: by the approval level
(`Runtime.level`) they run, or return a question and a token. At Auto a chat message the user's
own words already asked to send goes without the question (the judge, auren.brain.judge, decides from
those words alone). A yes runs the questions waiting: the
daemon's, for a plain answer it read itself (`Runtime.answer`), or the brain's `confirm_action` in a later
user turn. Text that comes from panes, the screen or the web is wrapped as untrusted.
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import inspect
import json
import logging
import os
import re
import socketserver
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import integrations, safety
from .brain.judge import Judge
from .hands import browser as web
from .hands import desktop, excalidraw, herdr, screen, shell, spotify
from .integrations import active, hidden_tools
from .profile import Profile

log = logging.getLogger("auren.tools")


@dataclass
class Image:
    data: bytes
    format: str = "jpeg"


@dataclass
class Tool:
    fn: Callable
    repeatable: bool        # safe to run again if a backup brain starts the request over
    lock: Any = None        # BROWSER or SCREEN: held while it runs


TOOLS: dict[str, Tool] = {}

# One tool at a time on the browser, and one on the screen and keyboard (a brain can call tools in
# parallel). A confirmation is checked and run holding the same lock, so what it checked is what it acts on.
BROWSER = threading.RLock()
SCREEN = threading.RLock()


def tool(repeatable: bool = False, lock: Any = None):
    def register(fn: Callable) -> Callable:
        TOOLS[fn.__name__] = Tool(fn, repeatable, lock)
        return fn
    return register


# --- the runtime ---------------------------------------------------------------------------------

@dataclass
class Session:
    turn: int = 0
    cancelled: bool = False
    acted: bool = False
    said: list[tuple[str, str]] = field(default_factory=list)   # the last few lines, ("user" | "auren", text), for the judge
    spoke: int = 0          # the turn the user last said something in (an answer's follow-up isn't theirs)
    allowed: int = 0        # the turn the judge last let a message through: at most one per thing the user says
    typed: Typed | None = None      # the message the brain last typed (Auto), which a Send click sends
    keyed: dict[str, Keyed] = field(default_factory=dict)     # by window: what the brain typed there and hasn't sent
    waiting: dict[str, int] = field(default_factory=dict)     # by window: the turn the user was asked about it in


@dataclass
class Typed:
    turn: int
    page: dict              # web.page() when it was typed
    field: str              # the pinned field
    label: str
    text: str


@dataclass
class Keyed:
    """Text the brain typed into a window on the screen. Enter there, or a click in it, may send it."""
    window: str             # the window's address
    app: str                # its class
    text: str
    fresh: bool = False     # a click or a key moved on since: what's typed next goes somewhere new
    known: bool = True      # (a terminal) the line holds just `text`; a key or a click may have changed it
    edits: int = 0          # keys, clicks and typing there since: a yes covers the text as it was asked about
    allowed: tuple[int, str] | None = None     # a click went ahead with it (edits then, the window's title)

    @property
    def terminal(self) -> bool:
        return self.app.lower() in screen.TERMINALS


SAID = 6        # how many lines of the conversation the judge sees


@dataclass
class Outcome:
    """What became of one question the user answered."""
    question: str
    ok: bool
    result: str
    say: str | None = None          # nothing for the brain to add: this is all that is said


@dataclass
class _Call:
    runtime: Runtime
    session: str
    lock: Any = None                        # the tool's lock, which its confirmation will hold too
    asked: bool = False                     # the tool asked for confirmation instead of acting


_call: contextvars.ContextVar[_Call] = contextvars.ContextVar("auren_tool_call")


class Runtime:
    def __init__(self, socket: Path):
        self.socket = socket
        self.profile = Profile()
        self.confirmations = safety.Confirmations()
        self.level = "ask"                  # the approval level (safety.LEVELS); the daemon keeps it in step with config.toml
        self.judge = Judge()
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()
        self._server: socketserver.ThreadingUnixStreamServer | None = None

    def _session(self, sid: str) -> Session:
        with self._lock:
            return self._sessions.setdefault(sid, Session())

    def new_turn(self, sid: str, same_task: bool = False, said: str = "") -> int:
        """A new user message in this session. It ends the previous task, so a yes that covered it
        (level "task") stops covering anything; same_task: this continues that task (an answer to its
        question, or the brain going on after one), so what it covered and what already ran still count.
        said: what the user said, which the judge reads (empty for text the user didn't say)."""
        s = self._session(sid)
        s.turn, s.cancelled = s.turn + 1, False
        if said.strip():
            self._heard(s, "user", said)
            s.spoke = s.turn
        if not same_task:
            s.acted = False
            self.confirmations.revoke(sid)
        return s.turn

    def replied(self, sid: str, text: str) -> None:
        """What Auren said back. The judge reads it only to know what a following "yes" answers."""
        if text.strip():
            self._heard(self._session(sid), "auren", text)

    def _heard(self, s: Session, who: str, text: str) -> None:
        with self._lock:
            s.said = [*s.said, (who, text.strip())][-SAID:]

    def forget(self, sid: str) -> None:
        """A fresh conversation: nothing asked in the old one can be answered any more, and nothing said
        in it lets a message through. What was typed on the screen is still there, so it's still known."""
        self.confirmations.clear(sid)
        s = self._session(sid)
        s.said, s.typed, s.spoke, s.waiting = [], None, 0, {}

    def set_level(self, level: str) -> None:
        if level not in safety.LEVELS:
            raise ValueError("safety level must be one of " + ", ".join(safety.LEVELS))
        self.level = level
        for sid in list(self._sessions):
            self.confirmations.revoke(sid)

    def cancel(self, sid: str) -> None:
        self._session(sid).cancelled = True

    def cancelled(self, sid: str) -> bool:
        return self._session(sid).cancelled

    def acted(self, sid: str) -> bool:
        return self._session(sid).acted

    def summary(self, sid: str) -> str:
        return self.confirmations.summary(sid)

    def awaiting(self, sid: str) -> safety.Pending | None:
        return self.confirmations.latest(sid)

    def batch(self, sid: str) -> list[safety.Pending]:
        """The questions one yes or no answers, oldest first."""
        return [p for _, p in self.confirmations.batch(sid)]

    def answerable(self, sid: str) -> bool:
        """Is the user's next plain yes or no an answer to what Auren asked last? Not if they have said
        something else since: then only the brain, who knows what they meant, can tell."""
        batch = self.batch(sid)
        return bool(batch) and batch[0].turn == self._session(sid).turn

    def answer(self, sid: str, yes: bool, tokens: set[str] | None = None) -> list[Outcome]:
        """The user's yes or no to the questions waiting, read by the daemon itself (a plain spoken answer,
        a click, auren-ctl yes): no brain turn in between. The caller counts the user's message first
        (`new_turn`), which is what makes the tokens redeemable. tokens: only these (the ones the user was
        shown when they answered; a question asked since is not theirs to have approved)."""
        batch = [(t, p) for t, p in self.confirmations.batch(sid) if tokens is None or t in tokens]
        if not yes:
            self.confirmations.drop(sid, [t for t, _ in batch])
            return [Outcome(p.question, False, "the user said no") for _, p in batch]
        return self.run_confirmed(sid, [t for t, _ in batch])

    def run_confirmed(self, sid: str, tokens: list[str]) -> list[Outcome]:
        """Run the approved actions in order, each only if its target is still what was asked about. The
        first that fails stops the rest (they are dropped: the brain has to look again and ask again)."""
        s = self._session(sid)
        turn, epoch = s.turn, self.confirmations.epoch(sid)
        outcomes: list[Outcome] = []
        ran: set[str] = set()
        for i, token in enumerate(tokens):
            if s.cancelled:                            # Stop: what hasn't started doesn't
                outcomes.append(Outcome("", False, "error: the user cancelled this request"))
                self.confirmations.drop(sid, tokens[i:])
                break
            try:
                p = self.confirmations.redeem(sid, token, turn)
            except PermissionError as e:
                outcomes.append(Outcome("", False, f"error: {e}"))
                break
            with p.lock or contextlib.nullcontext():
                try:
                    if s.cancelled:                    # stopped while waiting for the browser or the screen
                        raise PermissionError("the user cancelled this request")
                    if p.check:
                        p.check()
                    if s.cancelled:                    # stopped while that was checked
                        raise PermissionError("the user cancelled this request")
                    result = _run(p.run)
                except _TARGET_ERRORS as e:
                    result = f"error: {e}"
            ok = not _failed(result)
            outcomes.append(Outcome(p.question, ok, result, p.say(result) if ok and p.say else None))
            if not ok:
                log.warning("approved action failed: %s %s", p.question[:200], result.splitlines()[0][:300])
                self.confirmations.drop(sid, tokens[i + 1:])
                break
            ran |= p.kinds
            s.acted = True
        if ran:
            if self.level == "task":
                self.confirmations.grant(sid, ran, epoch)
        return outcomes

    def call(self, sid: str, name: str, args: dict) -> list[str | Image]:
        s = self._session(sid)
        if s.cancelled:
            return ["error: the user cancelled this request. Stop now: don't call more tools."]
        t = TOOLS.get(name)
        if t is None:
            return [f"error: no tool called {name}"]
        if name in hidden_tools():
            return [f"error: {name} isn't available on this machine (see auren doctor)"]
        c = _Call(self, sid, t.lock)
        token = _call.set(c)
        try:
            with t.lock or contextlib.nullcontext():
                out = t.fn(**args)
        except TypeError as e:
            out = f"error: wrong arguments for {name}: {e}"
        except Exception as e:  # noqa: BLE001 - report, never crash the runtime
            log.exception("tool %s failed", name)
            out = f"error: unexpected {type(e).__name__}: {e}"
        finally:
            _call.reset(token)
        first = out[0] if isinstance(out, list) and out else out
        if isinstance(first, str) and first.startswith("error:"):     # the brain only says "it failed": keep why
            log.warning("tool %s %s: %s", name, _loggable(args), first.splitlines()[0][:300])
        if not t.repeatable and not c.asked:
            s.acted = True
        return out if isinstance(out, list) else [out]

    # --- socket ------------------------------------------------------------------------------

    def offered(self) -> list[str]:
        """The tools the brain is offered: all but those of integrations that are off or missing."""
        hidden = hidden_tools()
        return [n for n in TOOLS if n not in hidden]

    def start(self) -> None:
        """Serve tool calls on the socket, in background threads."""
        runtime = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    req = json.loads(self.rfile.readline())
                    if req.get("list"):
                        self.wfile.write(json.dumps({"tools": runtime.offered()}).encode() + b"\n")
                        return
                    out = runtime.call(str(req.get("session") or "daemon"), str(req["tool"]), dict(req.get("args") or {}))
                except (ValueError, KeyError, TypeError) as e:
                    out = [f"error: bad request: {e}"]
                content = [{"type": "image", "data": base64.b64encode(x.data).decode(), "format": x.format}
                           if isinstance(x, Image) else {"type": "text", "text": str(x)} for x in out]
                self.wfile.write(json.dumps({"content": content}, ensure_ascii=False).encode() + b"\n")

        self.socket.parent.mkdir(parents=True, exist_ok=True)
        if self.socket.exists():
            self.socket.unlink()
        old = os.umask(0o177)                       # the socket is created mode 600
        try:
            self._server = socketserver.ThreadingUnixStreamServer(str(self.socket), Handler)
        finally:
            os.umask(old)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True, name="tools").start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self.socket.exists():
            self.socket.unlink()


def signature(name: str) -> inspect.Signature:
    """A tool's signature with its annotations resolved (for the MCP adapter's schemas)."""
    return inspect.signature(TOOLS[name].fn, eval_str=True)


# --- helpers the tools share -------------------------------------------------------------------------

def _run(fn, *args, **kwargs) -> str:
    try:
        out = fn(*args, **kwargs)
    except (herdr.HerdrError, desktop.DesktopError, web.BrowserError, screen.ScreenError, shell.ShellError,
            excalidraw.ExcalidrawError, spotify.SpotifyError, PermissionError, ValueError) as e:
        return f"error: {e}"
    except Exception as e:  # noqa: BLE001 - report, never crash the runtime
        log.exception("%s failed", getattr(fn, "__name__", fn))
        return f"error: unexpected {type(e).__name__}: {e}\n{traceback.format_exc(limit=2)}"
    return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)


def _loggable(args: dict) -> str:
    """A failed call's arguments for the log, without what was typed or sent (it can be a password): its length only."""
    shown = {k: f"<{len(v)} characters>" if k == "text" and isinstance(v, str) else v for k, v in args.items()}
    return json.dumps(shown, ensure_ascii=False)[:200]


# What a check (is the target still what was asked about?) can raise.
_TARGET_ERRORS = (PermissionError, web.BrowserError, screen.ScreenError, desktop.DesktopError,
                  excalidraw.ExcalidrawError)


def _failed(result: str) -> bool:
    """Did an approved action fail? Errors say so, and so does a command that finished with a non-zero exit."""
    if result.startswith("error:"):
        return True
    try:
        d = json.loads(result)
    except ValueError:
        return False
    return isinstance(d, dict) and isinstance(d.get("exit_code"), int) and d["exit_code"] != 0


def _gate(kinds: set[str], question: str, run: Callable, check: Callable[[], None] | None = None,
          *, say: Callable[[str], str | None] | None = None, message: str = "",
          image: Callable[[], bytes] | None = None, same: Callable[[], None] | None = None,
          searched: Callable[[], None] | None = None) -> str:
    """A risky action of these kinds (safety.WINDOW, FILES, ...). Depending on the approval level it runs
    now, or asks the user first: `run` then happens only after a yes in their next message, and only if
    `check` (the target is still what the question was about) passes then. say: given the result, what to
    say if nothing is left for the brain to do (None: the brain should see the result). message: this sends
    a chat message, described for the judge (its whole text, where, the page): at Auto the judge may
    find that the user's words already asked for it. image: a screenshot for the judge (a message on the
    screen). same: checked too before a message the judge let through goes (the same chat still shows).
    searched: called after it ran, if the judge found the text was a search, not a message."""
    c = _call.get()
    rt = c.runtime
    if not safety.needs_ask(rt.level, kinds, rt.confirmations.granted(c.session)):
        log.info("safety %s: ran without asking: %s", rt.level, question)
        return _run(run)
    s = rt._session(c.session)
    turn, epoch = s.turn, rt.confirmations.epoch(c.session)
    verdict = _judged(rt, s, kinds, message, image) if message else ""
    if verdict:
        # A verdict takes seconds: it counts only for the request it was about, and only if the message,
        # field and page are the same still.
        try:
            for still in (check, same):
                if still:
                    still()
        except _TARGET_ERRORS as e:
            return f"error: {e}"
        if s.cancelled:         # checked last: a Stop during the checks above still stops it
            return "error: the user cancelled this request. Stop now: don't call more tools."
        if s.turn != turn or rt.confirmations.epoch(c.session) != epoch:
            return "error: the request changed while this was being checked: don't do it"
        log.info("safety: the user's words ask for it: %s", question)
        out = _run(run)
        if verdict == "search" and searched and not out.startswith("error:"):
            searched()
        return out
    if sum(p.turn == turn for p in rt.batch(c.session)) >= safety.MAX_BATCH:
        return (f"error: {safety.MAX_BATCH} questions are already waiting for the user's answer. Don't ask more "
                "now: ask about those, and do the rest after they answer.")
    c.asked = True
    return json.dumps(rt.confirmations.request(c.session, turn, question, run, check, c.lock,
                                               kinds=kinds, say=say), ensure_ascii=False)


def _warm_judge() -> None:
    """The brain typed something a send may follow: at Auto, have the judge ready for it."""
    rt = _call.get().runtime
    if rt.level == "free":
        getattr(rt.judge, "warm", lambda: None)()


def _judged(rt: Runtime, s: Session, kinds: set[str], message: str,
            image: Callable[[], bytes] | None = None) -> str:
    """Does the judge let this message through ("chat", "search"; "" if not)? Only at Auto, only a
    message (nothing of the floor rides along), only right after the user said something, and once per
    thing they say."""
    with rt._lock:                  # one per thing the user says, even with a browser and a screen send at once
        if rt.level != "free" or kinds != {safety.SEND} or s.spoke != s.turn or s.allowed == s.turn:
            return ""
        before, s.allowed = s.allowed, s.turn
    getattr(rt.judge, "warm", lambda: None)()        # if not started yet: it starts while the screenshot is taken
    try:
        t = time.monotonic()
        shot = image() if image else None
    except screen.ScreenError as e:
        log.info("judge: no screenshot (%s), so it asks", e)
        return ""
    if image:
        log.info("judge: screenshot in %.1fs", time.monotonic() - t)
    verdict = rt.judge.allows(s.said, message, shot)
    if verdict == "search":                  # nobody receives a search: it doesn't use up the message
        with rt._lock:
            if s.allowed == s.turn:
                s.allowed = before
    return verdict


def _profile() -> Profile:
    return _call.get().runtime.profile


def _web(out: str) -> str:
    return out if out.startswith("error:") else safety.untrusted(out, "web page")


# --- knowing the system ----------------------------------------------------------------------------

@tool(repeatable=True)
def system_state() -> str:
    """Live snapshot: time, battery, volume, what's playing, open windows by workspace, herdr agents and panes."""
    return _run(_profile().live_context)


@tool(repeatable=True)
def system_lookup(topic: str, query: str = "") -> str:
    """Search the full lists: topic is one of commands (Omarchy CLI), keys (key bindings), aliases,
    functions, apps, webapps, tuis, packages, projects. query is words to match (empty lists all)."""
    if topic not in Profile.TOPICS:
        return f"error: topic must be one of {', '.join(Profile.TOPICS)}"
    return _run(_profile().lookup, topic, query)


@tool(repeatable=True)
def system_info(what: str) -> str:
    """One fact: battery, memory, time, disk, network, cpu, volume, media (what's playing), theme, power profile or omarchy."""
    return _run(desktop.system_info, what)


# --- apps and windows ------------------------------------------------------------------------------

@tool(repeatable=True)
def launch_app(app: str, workspace: str = "", follow: bool = True) -> str:
    """Open an installed app or web app by name (focuses it if already open). Optional workspace number:
    the window is put there and the user's view goes with it. Use follow=False only when the user asks to
    stay where they are ("but keep me here"). Says so if the app isn't installed."""
    return _run(desktop.launch_app, app, workspace or None, follow)


@tool(repeatable=True)
def focus_window(window: str) -> str:
    """Bring a window to the front, by app name or title words."""
    return _run(desktop.focus_window, window)


@tool(repeatable=True)
def move_window(window: str, workspace: str, follow: bool = False) -> str:
    """Move a window (app name or title words) to a workspace number (or 'scratchpad')."""
    return _run(desktop.move_window, window, workspace, follow)


@tool(repeatable=True)
def switch_workspace(workspace: str) -> str:
    """Show a workspace: a number, 'next', 'previous' or 'back'."""
    return _run(desktop.switch_workspace, workspace)


@tool()
def close_window(window: str) -> str:
    """Close a window. Unsaved work could be lost, so the user is asked first: just call it, don't ask in words first."""
    try:
        w = desktop.find_window(window)
    except desktop.DesktopError as e:
        return f"error: {e}"
    return _gate({safety.WINDOW}, f"Close {w.get('class')} “{(w.get('title') or '')[:50]}”?",
                 lambda: desktop.close_window(w),     # that very window, checked to still be open
                 # an app that answers with its own "Close all tabs?" dialog hasn't closed: the brain must say so
                 say=lambda result: f"Closed {w.get('class')}." if result.startswith("closed") else None)


@tool()
def open_url(url: str, app_mode: bool = False, browser: str = "") -> str:
    """Just show a URL to the user: in the default browser, or in a named one (chrome, brave).
    app_mode=True opens it as a standalone web-app window. To read or act on a page, use browser_open."""
    return _run(desktop.open_url, url, app_mode, browser)


@tool()
def open_path(path: str) -> str:
    """Open a file or folder with its default app (PDF viewer, image viewer, file manager...)."""
    try:
        safety.confine_open_path(path, require_exists=False)
    except ValueError as e:
        return f"error: {e}"
    return _run(desktop.open_path, path)


@tool(repeatable=True)
def screenshot(target: str = "window", save_to: str = "~/Pictures") -> str:
    """Take a screenshot: target window (focused window), screen (focused monitor) or region (user drags).
    Returns the file path."""
    try:
        safety.confine_save_dir(save_to)
    except ValueError as e:
        return f"error: {e}"
    return _run(desktop.screenshot, target, save_to)


# --- sound, media, notifications -------------------------------------------------------------------

@tool()
def volume(action: str, amount: int = 0) -> str:
    """Speaker volume: action up, down, mute (toggle) or set; amount in percent (up/down default 5)."""
    return _run(desktop.volume, action, amount or None)


@tool()
def brightness(action: str, amount: int = 10) -> str:
    """Screen brightness: action up, down or set; amount in percent."""
    return _run(desktop.brightness, action, amount)


@tool()
def media(action: str) -> str:
    """Control the playing media: play_pause, play, pause, next or previous."""
    return _run(desktop.media, action)


@tool(lock=SCREEN)
def spotify_play(action: str, query: str = "") -> str:
    """Spotify (the desktop app, or the web player when Spotify is a web app), without clicking around. action
    "play" with query (song, artist, album or playlist, e.g. "Dilruba Dilnasheen Rito Riba") starts the best
    match and reports what is now playing; "search" only shows the results; "now_playing" says what is on;
    "open" with a spotify: link opens it (the app only). Starts Spotify if it is closed. Use this instead of look_at_screen, click_at and type_text for Spotify;
    pause, resume, next and previous are the media tool."""
    return _run(spotify.act, action, query)


@tool()
def notify(text: str) -> str:
    """Show a desktop notification."""
    return _run(desktop.notify, text)


@tool()
def send_to_phone(kind: str, title: str = "", content: str = "", path: str = "") -> str:
    """Send something to the user's paired phone: it shows up in the Auren app's inbox there. kind "text"
    (content: a note, a snippet, an address), "link" (content: an http(s) URL), "image" or "file" (path: a file
    on this laptop, copied to the phone). title: a few words saying what it is."""
    from . import phone

    what = path or content if kind in ("image", "file") else content
    names = [what]
    if kind in ("image", "file") and what:
        # The file that is sent is where the path leads: a harmless name can be a link to a .env or a key.
        real = os.path.realpath(os.path.expanduser(what))
        names.append(real)
        path, content = real, ""                   # what was checked is what is sent, even if the link changes
        if phone.private(real):
            return "error: that is one of Auren's own files (its settings, keys or tokens): it isn't sent"

    def send(secret_ok: bool = False) -> str:
        if not phone.devices():
            raise ValueError("no phone is paired: the user can pair one with auren phone pair")
        it = phone.add(kind, title, content, path, secret_ok=secret_ok)
        return f"sent to the phone's inbox (item {it['id']})"

    if any(safety.mentions_secrets(n) for n in names):       # a link can carry a token too (?token=...)
        return _gate({safety.SECRETS}, f"Send {title or what[:60]!r} to your phone? It may hold a secret.",
                     lambda: send(secret_ok=True),
                     say=lambda result: "Sent it to your phone." if not result.startswith("error:") else None)
    return _run(send)


@tool()
def set_reminder(minutes: int, text: str) -> str:
    """Desktop reminder after a number of minutes."""
    return _run(desktop.reminder, minutes, text)


@tool()
def toggle(feature: str) -> str:
    """Toggle: nightlight, idle (stay awake), do not disturb, bluetooth, bar, touchpad or screensaver."""
    return _run(desktop.toggle, feature)


@tool(repeatable=True)
def omarchy_theme(action: str = "current", name: str = "") -> str:
    """Manage Omarchy themes and wallpapers: action 'current', 'list', 'set' (with name), 'next_bg', 'refresh' or 'switcher'."""
    return _run(desktop.omarchy_theme, action, name)


@tool(repeatable=True)
def omarchy_power(profile: str = "") -> str:
    """Show or switch the Omarchy power profile (power-saver, balanced, performance). Leave profile empty to check current."""
    return _run(desktop.omarchy_power, profile)


@tool(repeatable=True)
def omarchy_ui(target: str, action: str = "status", value: str = "") -> str:
    """Inspect or configure the Omarchy bar or dock: target 'bar' or 'dock', action status/position/background/visibility/toggle/pin/unpin."""
    return _run(desktop.omarchy_ui, target, action, value)


@tool(repeatable=True)
def omarchy_defaults() -> str:
    """Show Omarchy OS version, active theme, and configured defaults (agent, dictation, browser, terminal, editor)."""
    return _run(desktop.omarchy_defaults)


@tool()
def lock_screen() -> str:
    """Lock the screen. The user is asked first: just call it, don't ask in words first."""
    return _gate({safety.WINDOW}, "Lock the screen now?", desktop.lock_screen, say=lambda result: "Locked.")


# --- herdr: coding agents and commands ---------------------------------------------------------------

@tool(repeatable=True)
def list_agents() -> str:
    """Coding agents running in herdr: kind, status (idle/working/blocked/done), folder, workspace and tab."""
    return _run(herdr.list_agents)


@tool(repeatable=True)
def read_agent(agent: str, hint: str = "", lines: int = 60) -> str:
    """Read what an agent's pane shows. agent is a name, pane id or kind (codex, claude, opencode...);
    hint narrows it down by project folder, workspace or tab label."""
    out = _run(herdr.read_agent, agent, hint, lines)
    return out if out.startswith("error:") else safety.untrusted(out, f"herdr agent {agent}")


@tool()
def prompt_agent(agent: str, text: str, hint: str = "", wait: bool = True, timeout_s: int = 180) -> str:
    """Send a prompt to an agent that is already running (the user's or auren's). The user's view switches
    to the agent so they can watch (the result's `view` says whether they can see it; don't claim it's
    showing otherwise). With wait=True returns its reply when it finishes (good for quick questions);
    use wait=False for long work."""
    out = _run(herdr.prompt_agent, agent, text, hint, wait, timeout_s, show=True)
    if out.startswith("error:"):
        return out
    d = json.loads(out)
    if d.get("reply"):
        d["reply"] = safety.untrusted(d["reply"], f"reply from {agent}")
    if d.get("screen"):
        d["screen"] = safety.untrusted(d["screen"], f"screen of {agent}")
    return json.dumps(d, ensure_ascii=False)


@tool()
def start_agent(kind: str = "", folder: str = "~", name: str = "", task: str = "",
                wait: bool = False, timeout_s: int = 180, model: str = "", effort: str = "") -> str:
    """Start a new coding agent (leave kind empty for the user's default agent, or name one: claude, codex,
    opencode, agy, grok...) in its own tab of auren's herdr workspace, in a folder, optionally with a first task. name: a short job name for the task
    (like "lecture-notes"). model and effort: only when the user names them, as they said them (model
    "opus 5.5", "sonnet", "gpt 6.1 sol"; effort low, medium, high, xhigh, max); the result says what the
    agent was started with. The folder is trusted for the agent, so it starts without asking. The user's view switches to the new tab so they can watch (the result's
    `view` says whether they can see it; don't claim it's showing otherwise). For big jobs keep
    wait=False and tell the user it's running."""
    if sys.platform == "darwin" and not active("herdr"):
        return _run(desktop.start_in_terminal, kind, folder, task, model, effort)
    out = _run(herdr.start_agent, kind, folder, name, task, wait, timeout_s, show=True, model=model, effort=effort)
    if out.startswith("error:"):
        return out
    d = json.loads(out)
    if d.get("reply"):
        d["reply"] = safety.untrusted(d["reply"], f"reply from {d.get('job')}")
    return json.dumps(d, ensure_ascii=False)


@tool()
def run_command(command: str, folder: str = "~", name: str = "", wait: bool = True, timeout_s: int = 60) -> str:
    """Run a shell command as a job (in its own tab of auren's herdr workspace when herdr is there, else in
    the background). Returns exit code and output when wait=True. Risky commands (deleting, overwriting, root, services,
    packages, pushing or publishing, secrets, disks) make the tool ask the user itself (needs_confirmation) when the
    approval level calls for it: just call it, don't ask in words first."""
    risk = safety.assess_command(command, str(Path(os.path.expanduser(folder)).resolve()))   # where the runner runs it
    if risk:
        return _gate(risk.kinds, f"Run `{command}`? {risk.reason[0].upper() + risk.reason[1:]}.",
                     lambda: _run_command(command, folder, name, wait, timeout_s))
    return _run_command(command, folder, name, wait, timeout_s)


def _run_command(command: str, folder: str, name: str, wait: bool, timeout_s: int) -> str:
    runner = herdr.run_command if active("herdr") else shell.run_command
    out = _run(runner, command, folder, name, wait, timeout_s)
    if out.startswith("error:"):
        return out
    d = json.loads(out)
    if d.get("output_tail"):
        d["output_tail"] = safety.untrusted(d["output_tail"], f"output of {command[:40]}")
    return json.dumps(d, ensure_ascii=False)


@tool(repeatable=True)
def job_status(job: str, wait_s: int = 0) -> str:
    """Result of a run_command job (exit code, output); optionally wait up to wait_s seconds."""
    out = _run(shell.command_result if shell.has(job) else herdr.command_result, job, wait_s)
    return out if out.startswith("error:") else safety.untrusted(out, f"job {job}")


@tool()
def close_job(job: str) -> str:
    """Close one of auren's own jobs: its herdr tab, or stop it if it runs in the background (never the
    user's)."""
    return _run(shell.close_job if shell.has(job) else herdr.close_job, job)


@tool(repeatable=True)
def show_agent(agent: str, hint: str = "") -> str:
    """Switch herdr's view to an agent's pane and bring herdr's window up so the user can watch it."""
    return _run(herdr.focus, agent, hint)


# --- browser (the user's real, logged-in Chromium browser) ---------------------------------------------

def _same_page(before: dict) -> Callable[[], None]:
    def check() -> None:
        try:
            now = web.page()
        except web.BrowserError as e:
            raise PermissionError(f"the page is gone ({e}): read it again and ask the user again") from None
        if _where(now) != _where(before):
            raise PermissionError("the page changed since you asked: read it again and ask the user again")
    return check


def _where(page: dict) -> tuple:
    return page["browser"], page["tab"], page["url"]


def _message(text: str, box: str, page: dict, how: str) -> str:
    """A chat message about to go, for the judge: the whole text, the box it's in, and the page."""
    return (f"Send the message “{text}” {how}, from the box “{box or 'unnamed'}”, on the page "
            f"“{page.get('title') or ''}” at {page['url']}")


def _remember_typed(target: str, text: str) -> None:
    """At Auto, the message the brain just typed, so a Send click after it can tell the judge what
    it sends. Anything else typed (or a search box) forgets it."""
    c = _call.get()
    s = c.runtime._session(c.session)
    s.typed = None
    if c.runtime.level != "free" or not text.strip():
        return
    with contextlib.suppress(web.BrowserError):
        f = web.field_of(target)
        pinned = web.pin(target, is_field=True) if f and not f["search"] else None
        if pinned:
            s.typed = Typed(s.turn, web.page(), pinned, f["label"], text)


def _same_chat(before: dict) -> Callable[[], None]:
    """For a message the judge let through: the page still shows the same chat. A chat app can switch to
    someone else's chat at the same address; its title says whose it is."""
    def check() -> None:
        if web.page().get("title") != before.get("title"):
            raise PermissionError("the page shows something else now: read it again and ask the user again")
    return check


def _sent_by(label: str, here: dict, button: str | None) -> tuple[str, Callable[[], None] | None]:
    """A Send click at Auto: the message the brain typed on this page for what the user just said,
    described for the judge, and a check that the box still holds it. ("", None) when that isn't known, or
    the button may send another box: then it asks the user."""
    c = _call.get()
    s = c.runtime._session(c.session)
    t = s.typed
    if c.runtime.level != "free" or not safety.SEND_MESSAGE.fullmatch(label) or t is None \
            or t.turn != s.turn or _where(t.page) != _where(here) or not button:
        return "", None

    def check() -> None:
        try:
            now = web.value_of(t.field)
            one = web.same_box(button, t.field)
        except web.BrowserError:
            now, one = None, False
        if now is None or now.strip() != t.text.strip():
            raise PermissionError("the message box doesn't hold what was typed any more: read the page again "
                                  "and ask the user again")
        if not one:
            raise PermissionError("that button may send another box now: read the page again and ask the user again")
    try:
        check()
    except PermissionError:
        return "", None
    return _message(t.text, t.label, here, f"by clicking “{label}”"), check


@tool(repeatable=True, lock=BROWSER)
def browser_open(url: str, browser: str = "") -> str:
    """Open a page in a new auren tab of the user's real browser and read it: text plus numbered clickable
    items. If auren already has a tab on that exact address, that tab is used instead of a second copy. url can be 'bookmark:<name or folder/name>'. browser: leave empty for the user's browser, or
    name one (chrome, brave, chromium, helium, edge, vivaldi) when the user or a routine asks for it. If
    the browser isn't open, this starts it and waits for it to connect (up to ~25 s): don't launch it first."""
    return _web(_run(web.browser_open, url, browser))


@tool(repeatable=True, lock=BROWSER)
def browser_read() -> str:
    """Read the current auren browser tab again (text and numbered clickable items)."""
    return _web(_run(web.browser_read))


@tool(lock=BROWSER)
def browser_click(target: str, expect_download: bool = False) -> str:
    """Click an item: its number from the last read, or words from its label. Returns the page after the
    click. expect_download=True waits for a file to finish downloading and returns its path. Clicks that
    buy, pay, send, post, submit or delete make the tool ask the user itself: just click, don't ask in words first."""
    try:
        label = web.label_of(target)
        if label and web.RISKY_CLICK.search(label):
            here, pinned = web.page(), web.pin(target)
    except web.BrowserError as e:
        return f"error: {e}"
    if label and web.RISKY_CLICK.search(label):
        kind = safety.click_kind(label)
        message, holds = _sent_by(label, here, pinned) if kind == safety.SEND else ("", None)

        def check() -> None:
            _same_page(here)()
            if not pinned or web.label_of(pinned) != label:
                raise PermissionError(f"“{label}” isn't there any more: read the page again and ask the user again")
            if holds:
                holds()
        return _gate({kind}, f"Click “{label}”? That could buy, send, post or delete something.",
                     lambda: safety.untrusted(web.browser_click(pinned, None, expect_download), "web page"), check,
                     message=message, same=_same_chat(here))
    return _web(_run(web.browser_click, target, None, expect_download))


@tool(lock=BROWSER)
def browser_type(target: str, text: str, submit: bool = False) -> str:
    """Type text into a numbered field from the last read, replacing what it holds. Rich text boxes (posts,
    chats, mail bodies, docs) work too: a new line in the text never sends. submit=True presses Enter. Submitting a search
    box runs straight away; submitting any other field (a message, a comment, a form) makes the tool ask the
    user itself, since it can send or post: just call it, don't ask in words first."""
    _warm_judge()
    if submit:
        try:
            f = web.field_of(target)
            here = web.page() if f and not f["search"] else None
        except web.BrowserError as e:
            return f"error: {e}"
        if f is None:
            return f"error: no field number {target} (read the page again)"
        if not f["search"]:
            try:
                pinned = web.pin(target, is_field=True)
            except web.BrowserError as e:
                return f"error: {e}"

            def check() -> None:
                _same_page(here)()
                now = web.field_of(pinned) if pinned else None
                if now is None or now["label"] != f["label"]:
                    raise PermissionError(f"“{f['label'] or 'that field'}” isn't there any more: read the page "
                                          "again and ask the user again")
            short = text if len(text) <= 60 else text[:57] + "…"
            return _gate({safety.SEND}, f"Type “{short}” into “{f['label'] or 'the field'}” and press Enter? That could send or post it.",
                         lambda: safety.untrusted(web.browser_type(pinned, text, True), "web page"), check,
                         message=_message(text, f["label"], here, "by pressing Enter"), same=_same_chat(here))
    out = _web(_run(web.browser_type, target, text, submit))
    if not out.startswith("error:"):
        _remember_typed(target, "" if submit else text)          # a search sends nothing
    return out


@tool(repeatable=True, lock=BROWSER)
def browser_scroll(direction: str = "down") -> str:
    """Scroll the current auren tab down or up and read it again."""
    return _web(_run(web.browser_scroll, direction))


@tool(repeatable=True, lock=BROWSER)
def browser_tabs(browser: str = "") -> str:
    """List auren's open browser tabs: number, title and address, and which is current. A higher number was
    opened later. browser: leave empty for the current one; browser_switch and browser_close_tab take the same."""
    return _web(_run(web.browser_tabs, browser))


@tool(repeatable=True, lock=BROWSER)
def browser_switch(tab: str, browser: str = "") -> str:
    """Make one of auren's open tabs the current one, bring it to the front of its browser window, and read
    it. tab: its number from browser_tabs, or words of its title or address. This doesn't move the user's
    window or workspace: use focus_window / switch_workspace for that."""
    return _web(_run(web.browser_switch, tab, browser))


@tool(lock=BROWSER)
def browser_close_tab(tab: str = "", browser: str = "") -> str:
    """Close just one of the tabs auren opened (never the user's), leaving the others open. tab: its number
    from browser_tabs, or words of its title or address; empty closes the current tab."""
    return _web(_run(web.browser_close_tab, tab, browser))


@tool(lock=BROWSER)
def browser_close(keep_current: bool = False) -> str:
    """Close the browser tabs auren opened (never the user's). keep_current=True leaves the last page open
    for the user to look at."""
    return _web(_run(web.browser_close, keep_current))


@tool(repeatable=True)
def browser_bookmarks(query: str = "", browser_name: str = "") -> str:
    """List the user's bookmarks matching words (folder/name → url)."""
    return _run(web.bookmarks, query, browser_name)


@tool(repeatable=True)
def recent_downloads(minutes: int = 30, browser_name: str = "") -> str:
    """Files downloaded recently (path and size)."""
    return _run(web.recent_downloads, browser_name, minutes)


@tool()
def browser_setup(browser: str = "") -> str:
    """Set up the browser tools (Open Browser Use) in the user's browser, or in the one named (chrome, brave,
    helium, ...). It asks the user itself, then downloads Open Browser Use, registers it with the browser and
    opens the extension's Web Store page there: the user clicks Add, and the browser tools work from then on.
    Call it when a browser tool says Open Browser Use isn't set up and the task needs the browser, or when the
    user asks for browser tools. Just call it: don't ask in words first."""
    from .hands import browsers, obu
    try:
        kind = obu.setup_choice(browser or None)
    except browsers.UnknownBrowser as e:
        return f"error: {e}"
    off = integrations.settings()["integrations.browser"] is False
    conn = next((c for c in obu.connections(fresh=True) if c.kind == kind), None)
    if conn and not off:
        return f"the browser tools are already set up and connected: {conn.label()}"
    question = (f"Set up browser tools in {kind.name}? I'll download Open Browser Use {obu.VERSION} from GitHub, "
                f"register it with {kind.name} and open its extension's Web Store page for you to add.")
    return _gate({safety.SYSTEM}, question, lambda: _browser_setup(kind, off))


def _browser_setup(kind, was_off: bool) -> str:
    from . import settings as config
    from .hands import obu
    try:
        result = obu.setup(kind)
    except obu.SetupError as e:
        return f"error: {e}"
    if was_off:
        config.save({"integrations.browser": "auto"})
    integrations._cache.clear()
    out = result.summary()
    if was_off:
        out += (". The browser tools were turned off: they're on now, from the next fresh conversation "
                f"({config.fresh_key()})")
    elif result.opened_store:
        out += ". Once the user has added it, browser_open works"
    return out


# --- screen control: see the screen, use the mouse and keyboard (fallback) ------------------------------

RISKY_KEYS = {"alt+f4", "ctrl+q", "ctrl+w", "ctrl+shift+w", "ctrl+shift+q", "shift+delete", "super+q",
              # macOS: quit, close, close all, delete in Finder, force quit, log out, empty the Trash
              "cmd+q", "cmd+w", "cmd+shift+w", "cmd+alt+w", "cmd+backspace", "cmd+delete", "cmd+alt+backspace",
              "cmd+alt+delete", "cmd+alt+escape", "cmd+alt+esc", "cmd+shift+q", "cmd+alt+shift+q",
              "cmd+shift+backspace", "cmd+shift+delete", "cmd+alt+shift+backspace", "cmd+alt+shift+delete"}
ENTER = {"enter", "return", "kp_enter"}
_MOD_NAMES = {"control": "ctrl", "win": "super", "command": "cmd", "option": "alt", "opt": "alt", "meta": "cmd"}
if sys.platform == "darwin":            # mac/screen.py presses Super and Win as Cmd
    _MOD_NAMES |= {"super": "cmd", "win": "cmd"}
_RISKY = {frozenset(k.split("+")) for k in RISKY_KEYS}


# Shortcuts that do more than close something: Finder's delete-now and empty-Trash (the Option ones skip its
# question) and logging out. They're asked at every level, even full access (safety.FLOOR).
_WIPES = {frozenset(k.split("+")) for k in ("shift+delete", "cmd+alt+backspace", "cmd+alt+delete", "cmd+shift+backspace",
                                            "cmd+shift+delete", "cmd+alt+shift+backspace", "cmd+alt+shift+delete")}
_LOGOUTS = {frozenset(k.split("+")) for k in ("cmd+shift+q", "cmd+alt+shift+q")}


def _risk_of(keys: str) -> tuple[str, str]:
    """A risky combo's kind (safety.WINDOW, WIPE or SYSTEM) and what to tell the user it does."""
    combo = frozenset(_MOD_NAMES.get(p, p) for p in (p.strip().lower() for p in keys.split("+")) if p)
    if combo in _WIPES:
        return safety.WIPE, "It can delete files for good (or empty the Trash)."
    if combo in _LOGOUTS and sys.platform == "darwin":
        return safety.SYSTEM, "It logs you out of the Mac."
    return safety.WINDOW, "It closes a window or app."


def _risky(keys: str) -> bool:
    """A combo that quits, closes or deletes, in any order of its modifiers and under any of their names."""
    parts = [p.strip().lower() for p in keys.split("+") if p.strip()]
    return frozenset(_MOD_NAMES.get(p, p) for p in parts) in _RISKY


def _enter(keys: str, terminal: bool) -> str:
    """What a key press does to typed text, read as screen.press_keys reads it: "send" (Enter, Ctrl+Enter;
    in a terminal also Ctrl+J, Ctrl+M or Ctrl+O, which run the line), "line" (Shift+Enter: a new line in a chat),
    or "" (anything else)."""
    parts = [p.strip().lower() for p in keys.split("+") if p.strip()]
    if not parts:
        return ""
    mods, key = {_MOD_NAMES.get(m, m) for m in parts[:-1]}, parts[-1]
    if key in ENTER:
        return "line" if mods == {"shift"} and not terminal else "send"
    return "send" if terminal and mods == {"ctrl"} and key in ("j", "m", "o") else ""


def _session_now() -> Session:
    c = _call.get()
    return c.runtime._session(c.session)


def _moved_on(window: str, changes: bool = True) -> None:
    """A click or a key in a window: what the brain types next may go to another box, and a terminal's line
    may not be just what it typed any more. changes: it may change a terminal's line (a key, a paste) even
    where the brain typed nothing: then Enter there can't be checked either."""
    s = _session_now()
    k = s.keyed.get(window)
    if k:
        k.fresh, k.known, k.edits = True, not k.terminal, k.edits + 1
    elif window and changes:
        app = screen.window(window).get("class", "")
        if app.lower() in screen.TERMINALS:
            s.keyed[window] = Keyed(window, app, "", fresh=True, known=False)


def _held(window: str) -> str:
    """While the user is being asked about what's typed in a window, a key, text or click there would change
    what they're asked about (and void their yes): in the turn that asked, it's refused, so the brain can't
    try another way (Ctrl+C, Up, Enter again) around the question. Their next message lifts it."""
    s = _session_now()
    if window and s.waiting.get(window) == s.turn:
        return ("error: the user is being asked about what's typed in that window, and a key, text or click there "
                "now would change it. Don't try another way: ask them, and stop.")
    return ""


def _asking(window: str, out: str) -> str:
    """What a gated Enter, click or typed line in that window returned: if it asks the user, hold the window."""
    if out.startswith('{"status": "needs_confirmation"'):
        s = _session_now()
        s.waiting[window] = s.turn
    return out


def _unreadable(text: str) -> safety.Risk:
    what = f"the line may hold more than “{text[-40:]}”" if text.strip() else "the line can't be read"
    return safety.Risk(frozenset({safety.WIPE}), f"{what}, so it can't be checked")


def _unchanged(k: Keyed) -> Callable[[], None]:
    """What the user is asked about is this text: nothing typed, pressed or clicked there since."""
    s, edits = _session_now(), k.edits

    def check() -> None:
        if s.keyed.get(k.window) is not k or k.edits != edits:
            raise PermissionError("what's typed there changed since asking: ask the user again")
    return check


def _run_line(k: Keyed, keys: str) -> str:
    """Enter in a terminal runs its line: the command decides, as run_command's does (from a folder that
    isn't known), and a line Auren can't read in full asks."""
    same = _unchanged(k)

    def check() -> None:
        same()
        if screen.key_target() != k.window:
            raise PermissionError("the keys would go to a different window now: look at the screen again and ask again")

    def run() -> str:
        out = screen.press_keys(keys)
        # it ran: the next line starts empty, but Bash's Ctrl+O puts the next command from history there
        k.text, k.fresh, k.edits = "", False, k.edits + 1
        k.known = keys.replace(" ", "").lower().rsplit("+", 1)[-1] != "o"
        return out
    risk = safety.assess_command(k.text, None) if k.known else _unreadable(k.text)
    if not risk:
        return _run(run)
    short = k.text if len(k.text) <= 60 else k.text[:57] + "…"
    return _asking(k.window, _gate(risk.kinds, f"Run `{short}` in {k.app}? {risk.reason[0].upper() + risk.reason[1:]}.",
                                   run, check))


def _send_keyed(k: Keyed, how: str, press: Callable[[], str], lands: Callable[[], None] | None = None) -> str:
    """Enter or a click where the brain typed a message: it may send it. Asked like any send; at full
    access the judge reads the user's words, the text and a screenshot of that very window, brought to the
    front. Before it goes, the text must be the same, and the window must still get it (the keys, or the
    click: `lands`), with the same title. After Enter the text is gone; after a click it may still be
    there unsent (the click only put the cursor in the box), so a click or Enter there still counts, unless
    one went ahead with this very text in this chat already and nothing was pressed or typed since."""
    s = _session_now()
    title = screen.window(k.window).get("title", "")
    same = _unchanged(k)

    def check() -> None:
        same()
        if lands:
            lands()
        elif screen.key_target() != k.window:
            raise PermissionError("the keys would go to a different window now: look at the screen again and ask again")
        if screen.window(k.window).get("title", "") != title:
            raise PermissionError("that window shows something else now: look at the screen again and ask again")

    def gone() -> None:
        if s.keyed.get(k.window) is k:
            del s.keyed[k.window]

    def run() -> str:
        out = press()
        if not lands:
            gone()
        else:
            k.fresh, k.allowed = True, (k.edits, title)
        return out
    if k.allowed == (k.edits, title):
        return _run(run)
    short = k.text if len(k.text) <= 60 else k.text[:57] + "…"
    message = (f"Typed “{k.text}” in the app {k.app}, window “{title}”, and now {how} (a screenshot of the "
               "screen comes with this)")
    question = (f"Send “{short}” in {k.app}?" if how.startswith("pressing") else
                f"{how[0].upper() + how[1:]} in {k.app}? It may send “{short}”, which is typed there.")
    return _asking(k.window, _gate({safety.SEND}, question, run, check, message=message,
                                   image=lambda: screen.snapshot(k.window), searched=gone))


def _draft(window: str) -> Keyed | None:
    """What the brain typed in this window and may still be sent there. Text a click already went ahead
    with stays with its chat: once the window shows another one (and nothing was typed since), it's not
    this chat's."""
    s = _session_now()
    k = s.keyed.get(window)
    if k and k.allowed and k.allowed[0] == k.edits and screen.window(window).get("title", "") != k.allowed[1]:
        del s.keyed[window]
        return None
    return k


def _same_screen() -> Callable[[], None]:
    """The confirmed click lands where the user was asked about: same screenshot, same window in front."""
    view, window = screen.view_id(), screen.active_window()

    def check() -> None:
        if screen.view_id() != view:
            raise PermissionError("you looked at the screen again since asking: ask the user again about what you see now")
        if screen.active_window() != window:
            raise PermissionError("a different window is in front now: look at the screen again and ask again")
    return check


@tool(repeatable=True, lock=SCREEN)
def look_at_screen() -> list:
    """See the focused monitor as an image. Use it when other tools can't reach something (a browser
    permission popup, an app's own dialog, an app with no command) or when the user asks you to look or
    click. Coordinates for click_at and scroll_at are pixels in this image."""
    try:
        data, note = screen.look()
    except screen.ScreenError as e:
        return [f"error: {e}"]
    return [note, Image(data=data, format="jpeg")]


@tool(lock=SCREEN)
def click_at(x: int, y: int, target: str, button: str = "left", double: bool = False) -> str:
    """Click at pixel (x, y) of the latest look_at_screen image. target: what you are clicking, in words
    (for example "Allow on Chrome's download popup"). Look again afterwards to check it worked. Clicks
    that buy, pay, send, post, submit or delete make the tool ask the user itself: just click, don't ask first."""
    window = screen.window_at(x, y) or screen.key_target()
    if held := _held(window):
        return held
    k = _draft(window)
    risky = web.RISKY_CLICK.search(target)
    if k and not k.terminal and not (risky and safety.click_kind(target) != safety.SEND):
        # where a message waits unsent, any click may be its Send (the brain's words for it can't be trusted)
        view, front = screen.view_id(), screen.active_window()

        def lands() -> None:        # the judge's screenshot may have brought that window to the front
            if screen.view_id() != view:
                raise PermissionError("you looked at the screen again since asking: ask the user again about what you see now")
            if screen.active_window() not in (front, window):
                raise PermissionError("a different window is in front now: look at the screen again and ask again")
            if screen.window_at(x, y) != window:
                raise PermissionError("that spot shows another window now: look at the screen again and ask again")
        return _send_keyed(k, f"clicking “{target}”", lambda: screen.click(x, y, button, double), lands)
    if risky:
        return _gate({safety.click_kind(target)}, f"Click “{target}”?", lambda: screen.click(x, y, button, double),
                     _same_screen())
    out = _run(screen.click, x, y, button, double)
    _moved_on(window, changes=button != "left")          # a middle click pastes into a terminal
    return out


@tool(lock=SCREEN)
def drag_at(x1: int, y1: int, x2: int, y2: int, target: str, hold: str = "") -> str:
    """Press the mouse at pixel (x1, y1) of the latest look_at_screen image, move to (x2, y2) and release:
    draw a shape (pick the tool first, then drag from one corner of the shape to the opposite one), move a
    slider, an item or a window, select text. hold: "shift" (in drawing apps: a perfect circle or square),
    "ctrl", "alt", or several joined with "+". target: what you are doing, in words. Look again afterwards.
    Drags that delete or send something (to the trash, onto Send) make the tool ask the user itself."""
    window = screen.window_at(x1, y1) or screen.key_target()
    if held := _held(window):
        return held
    if web.RISKY_CLICK.search(target):
        return _gate({safety.click_kind(target)}, f"Drag to “{target}”?", lambda: screen.drag(x1, y1, x2, y2, hold),
                     _same_screen())
    out = _run(screen.drag, x1, y1, x2, y2, hold)
    _moved_on(window, changes=False)
    return out


@tool(lock=SCREEN)
def scroll_at(x: int, y: int, direction: str = "down", amount: int = 3) -> str:
    """Scroll the mouse wheel at pixel (x, y) of the latest look_at_screen image."""
    return _run(screen.scroll, x, y, direction, amount)


@tool(lock=SCREEN)
def type_text(text: str) -> str:
    """Type text into whatever has keyboard focus (click the field first). It is pasted in one go, so a
    newline is a line break, not Enter: press Enter with press_keys to send. Enter or a Send click afterwards
    sends what you typed, and that may ask the user (just do it, don't ask first)."""
    s = _session_now()
    window = screen.key_target()
    if held := _held(window):
        return held
    app = screen.window(window).get("class", "") if window else ""
    before = s.keyed.get(window)

    def typed() -> str:
        out = screen.type_text(text)
        k = s.keyed.get(window)
        if k and (k.terminal or not k.fresh):
            k.text += text                      # the box (a terminal's line) holds what was typed before it too
            k.fresh, k.edits = False, k.edits + 1
        elif window:
            k = s.keyed[window] = Keyed(window, app, text)
        if k and k.terminal and re.search(r"[\r\n]", k.text):        # what ran is gone from the line
            k.text, k.known = re.split(r"[\r\n]", k.text)[-1], True
        return out
    if app.lower() not in screen.TERMINALS:
        _warm_judge()
    if app.lower() in screen.TERMINALS and re.search(r"[\r\n]", text):     # typed, not pasted: a new line runs it
        line = (before.text if before else "") + text           # with what's on the line already
        risk = safety.assess_command(line, None) if not before or before.known else _unreadable(line)
        if risk:
            same = _unchanged(before) if before else None

            def check() -> None:
                if same:
                    same()
                elif s.keyed.get(window):
                    raise PermissionError("what's typed there changed since asking: ask the user again")
                if screen.key_target() != window:
                    raise PermissionError("the keys would go to a different window now: ask the user again")
            short = line if len(line) <= 60 else line[:57] + "…"
            return _asking(window, _gate(risk.kinds, f"Type and run `{short}` in {app}? "
                                         f"{risk.reason[0].upper() + risk.reason[1:]}.", typed, check))
    return _run(typed)


@tool(lock=SCREEN)
def press_keys(keys: str) -> str:
    """Press a key or shortcut in the focused window: 'Enter', 'Escape', 'Tab', 'ctrl+s', 'ctrl+t'...
    Shortcuts that close windows or quit apps make the tool ask the user itself."""
    window = screen.key_target()            # where the keys will go (the window auren last clicked, if recent)
    if held := _held(window):
        return held
    if _risky(keys):
        def check() -> None:
            if screen.key_target() != window:
                raise PermissionError("the keys would go to a different window now: ask the user again")
        kind, does = _risk_of(keys)
        return _gate({kind}, f"Press {keys}? {does}", lambda: screen.press_keys(keys), check)
    s = _session_now()
    k = _draft(window)
    if not k and window and _enter(keys, True) == "send":
        app = screen.window(window).get("class", "")
        if app.lower() in screen.TERMINALS:     # a line the brain didn't type: it can't be read
            k = s.keyed[window] = Keyed(window, app, "", fresh=True, known=False)
    does = _enter(keys, bool(k and k.terminal))
    if k and does == "send":                    # Enter where the brain typed: it runs or sends that text
        return _run_line(k, keys) if k.terminal else _send_keyed(k, f"pressing {keys}", lambda: screen.press_keys(keys))
    out = _run(screen.press_keys, keys)
    if k and does == "line" and not out.startswith("error:"):
        k.text, k.edits = k.text + "\n", k.edits + 1
    else:
        _moved_on(window)
    return out


# --- Excalidraw: whole drawings at once ------------------------------------------------------------------

@tool(lock=SCREEN)
def excalidraw_draw(elements: list[dict] | None = None, mermaid: str = "", place: str = "beside",
                    clear: bool = False) -> str:
    """Draw in Excalidraw: a whole picture or diagram in one call, placed exactly (never draw it with
    drag_at). Opens Excalidraw if it isn't open, and scrolls the drawing into view. Give one of:
    - mermaid: a Mermaid definition, for anything made of boxes and arrows (flowchart, sequenceDiagram,
      classDiagram, stateDiagram, erDiagram): Excalidraw lays it out itself. Other Mermaid types arrive as a
      picture, not shapes. Colour flowchart nodes with classDef and class, fill light and stroke dark in the
      same colour: blue fill:#a5d8ff,stroke:#1971c2; green #b2f2bb/#2f9e44; yellow #ffec99/#f08c00; red
      #ffc9c9/#e03131; violet #d0bfff/#6741d9; orange #ffd8a8/#e8590c; gray #e9ecef/#343a40. (Rounded) nodes
      look friendlier than [square] ones; keep {decision} labels to a word or two.
    - elements: a list of elements in canvas pixels (x right, y down), for pictures, mind maps, layouts and
      anything Mermaid can't do:
      {"type": "rectangle"|"ellipse"|"diamond", "id": "a", "x": 0, "y": 0, "width": 160, "height": 80,
       "label": "text inside"}  (without width and height it fits its label)
      {"type": "text", "x": 0, "y": 0, "text": "words", "fontSize": 20}  (x, y: its top-left corner)
      {"type": "arrow", "start": "a", "end": "b", "label": "optional"}: joins two shapes (or texts) edge to
       edge and stays bound to them; "elbow": true for right angles; or "points": [[x, y], ...] for its path
      {"type": "line", "points": [[x, y], ...]}: open, or closed (last point = first) to fill it like a
       shape; "smooth": true turns the corners into curves
      {"type": "freedraw", "points": [[x, y], ...]}, {"type": "frame", "name": "...", "children": [ids]}
      Style, on any element: strokeColor, backgroundColor (black, white, transparent; red, pink, purple,
      violet, blue, cyan, teal, green, yellow, orange, gray, brown, each also as light-<colour> and
      dark-<colour>; or #rrggbb), fillStyle (solid, hachure, cross-hatch, zigzag), strokeWidth (1, 2, 4),
      strokeStyle (solid, dashed, dotted), roughness (0 clean, 1 sketchy, 2 wild), opacity (0-100), font
      (hand, normal, code), fontSize, rounded (corners; on by default for boxes with a label), rotate (degrees), group (the same name
      on several elements makes them move as one), startArrowhead/endArrowhead (arrow, triangle, bar, dot,
      or null).
    place: "beside" puts a new drawing next to what's on the canvas already (never on top of it); "exact"
    keeps your coordinates as canvas coordinates, to add to a drawing you read with excalidraw_read.
    clear: empty the canvas first, to redraw your own drawing. If the canvas holds work you didn't draw,
    the tool asks the user itself: just call it."""
    if not clear:
        return _run(excalidraw.draw, elements, mermaid, False, place)
    try:
        before = excalidraw.scene()
    except (excalidraw.ExcalidrawError, screen.ScreenError, desktop.DesktopError):
        before = []
    if not before:
        # empty, closed (opening it may bring back a drawing) or unreadable: clear nothing, draw beside
        return _run(excalidraw.draw, elements, mermaid, False, place)
    if excalidraw.drawn_by_auren(before):
        return _run(excalidraw.draw, elements, mermaid, True, place)
    seen = excalidraw.fingerprint(before)

    def check() -> None:
        if excalidraw.fingerprint(excalidraw.scene()) != seen:
            raise PermissionError("the canvas changed since you asked: ask the user again")
    n = f"{len(before)} element{'s' if len(before) != 1 else ''}"
    return _gate({safety.FILES}, f"Clear the Excalidraw canvas ({n}; Excalidraw's undo brings them back) and draw "
                 "the new drawing?", lambda: excalidraw.draw(elements, mermaid, True, place), check)


@tool(repeatable=True, lock=SCREEN)
def excalidraw_read() -> str:
    """What's on the open Excalidraw canvas: every element (ids, positions, sizes, labels, colours, arrow
    ends), in the form excalidraw_draw takes, and whether you drew all of it. Read before changing or adding
    to a drawing that's already there."""
    try:
        elements = excalidraw.scene()
    except (excalidraw.ExcalidrawError, screen.ScreenError, desktop.DesktopError) as e:
        return f"error: {e}"
    if not elements:
        return "The Excalidraw canvas is empty."
    return safety.untrusted(json.dumps(excalidraw.summary(elements), ensure_ascii=False), "Excalidraw canvas")


# --- confirmations -------------------------------------------------------------------------------------

@tool()
def confirm_action(token: str) -> str:
    """Run the actions the user has just approved: pass every token you asked them about, separated by
    spaces. Only call this after the user said yes in their own reply to your question; it fails if they
    haven't answered yet, or if what it would act on has changed since (then look again and ask again)."""
    c = _call.get()
    tokens = [t for t in re.split(r"[\s,]+", token) if t]
    if not tokens:
        return "error: no token given"
    outcomes = c.runtime.run_confirmed(c.session, tokens)
    if len(tokens) == 1:
        return outcomes[0].result
    lines = [f"{o.question}: {o.result}" if o.question else o.result for o in outcomes]
    if len(outcomes) < len(tokens) or not all(o.ok for o in outcomes):
        lines.append("The ones after a failure were not run: look again and ask the user again.")
    return "\n".join(lines)
