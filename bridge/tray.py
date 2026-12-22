#!/usr/bin/env python3
"""tray.py -- Windows system-tray front-end for claude_usage_bridge.py.

Runs the bridge's emit loop (claude_usage_bridge.run_loop) on a background
worker thread inside this same process, and shows its live state as a tray
icon so the failure mode PROTOCOL.md/README.md call out explicitly --
"a usage display that silently stops updating is worse than no display,
because the panel keeps showing a stale number that looks live" -- is
visible on the PC too, not just eventually on the board (which only
declares itself offline after 10s of serial silence).

Usage: pass the bridge's own flags straight through, e.g.

    pythonw tray.py --port COM5
    python tray.py --fake --stdout

CLI parsing, output construction, and the emit loop itself are 100%
claude_usage_bridge.py's own code (parse_args/build_outputs/run_loop) --
this file only supervises that loop on a thread and renders its state.

Requires pystray + Pillow (see requirements-tray.txt); claude_usage_bridge.py
itself stays stdlib-only regardless -- see the import guard just below.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional

try:
    import pystray
    from PIL import Image, ImageDraw
except ImportError:
    print(
        "tray.py requires pystray and Pillow, which aren't installed.\n"
        "Fix: pip install -r bridge/requirements-tray.txt",
        file=sys.stderr,
    )
    sys.exit(2)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_usage_bridge as bridge  # noqa: E402

APP_NAME = "Claude Usage Bridge"
LOG_PATH = Path(__file__).resolve().parent / "tray.log"
SHORTCUT_NAME = "ClaudeUsageBridgeTray.lnk"

# Where the tray's own session-mode/pin choice persists across restarts.
# Only the tray writes this -- claude_usage_bridge.py itself is stateless
# and takes --session-mode/--pin/--rotate-interval fresh each run. A value
# saved here takes priority over the --session-mode/--pin CLI args on the
# *next* tray launch (the whole point is "the tray remembers what you last
# picked in its menu"); pass the flags again, or delete this file, to
# override it.
SESSION_CONFIG_PATH = Path(__file__).resolve().parent / "tray_session_config.json"

# How long the worker can go without producing a snapshot before the tray
# treats it as stuck (e.g. a transcript-read path silently wedged) rather
# than merely between ticks. 2x the firmware's own 10s offline timeout.
STALE_AFTER_SECONDS = 20.0

# Claude logins have a fixed end date; start warning this long before it.
LOGIN_WARN_SECONDS = 3 * 24 * 3600.0


def load_session_config() -> dict:
    try:
        with open(SESSION_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_session_config(cfg: dict) -> None:
    try:
        SESSION_CONFIG_PATH.write_text(json.dumps(cfg), encoding="utf-8")
    except OSError as e:
        tray_log(f"could not save session config to {SESSION_CONFIG_PATH}: {e}")


# ---------------------------------------------------------------------------
# Safe stdio -- pythonw.exe has no console, so sys.stdout/sys.stderr are
# None. bridge.eprint() (and argparse's own error path) would crash the
# instant they're called with `'NoneType' object has no attribute 'write'`.
# Redirect to a log file whenever there's no real console; leave a real
# console alone so `python tray.py --fake --stdout` still prints normally.
# ---------------------------------------------------------------------------

def ensure_safe_stdio() -> Optional[object]:
    if sys.stdout is not None and sys.stderr is not None:
        return None
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    f = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
    sys.stdout = f
    sys.stderr = f
    return f


def tray_log(msg: str) -> None:
    """Tray-originated log lines (state transitions, lifecycle events) --
    always appended to LOG_PATH regardless of whether a console is present,
    so 'Open the log file' has something meaningful, and also echoed to
    stderr when one exists (console runs)."""
    line = f"[tray] {datetime.now().strftime('%H:%M:%S')} {msg}"
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    if sys.stderr is not None:
        try:
            print(line, file=sys.stderr)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Icons -- readable at 16x16. Shape/fill vary, not just colour. `error` is
# deliberately a different SHAPE (square) from every real state (circle) so
# it can never be confused with the legitimate `offline` reading.
# ---------------------------------------------------------------------------

def icon_active(size=64) -> Image.Image:
    fg = (46, 204, 113, 255)  # green
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = size * 0.06
    d.ellipse([pad, pad, size - pad, size - pad], fill=fg)  # solid full disc
    r = size * 0.14
    cx = cy = size / 2
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 255, 255, 235))
    return img


def icon_question(size=64) -> Image.Image:
    # Deliberately louder than icon_waiting (PROTOCOL.md: "question"
    # outranks "waiting" and must never be visually hidden behind it) -- a
    # solid disc like icon_active's, but a different colour (orange, not
    # green) and shape marker (a "?" drawn from primitives, not a font, so
    # it stays crisp at 16x16 without bundling/loading a font file).
    fg = (230, 126, 34, 255)
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = size * 0.06
    d.ellipse([pad, pad, size - pad, size - pad], fill=fg)
    cx = size / 2
    mark = (255, 255, 255, 235)
    stroke = max(2, int(size * 0.09))
    hook_box = [cx - size * 0.11, size * 0.20, cx + size * 0.11, size * 0.50]
    d.arc(hook_box, start=200, end=470, fill=mark, width=stroke)
    d.line([cx, size * 0.48, cx, size * 0.60], fill=mark, width=stroke)
    r = size * 0.05
    d.ellipse([cx - r, size * 0.72 - r, cx + r, size * 0.72 + r], fill=mark)
    return img


def icon_waiting(size=64) -> Image.Image:
    fg = (241, 196, 15, 255)  # amber
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = size * 0.06
    box = [pad, pad, size - pad, size - pad]
    d.pieslice(box, start=0, end=180, fill=fg)  # bottom half filled
    d.ellipse(box, outline=fg, width=max(2, int(size * 0.08)))  # full ring outline
    return img


def icon_idle(size=64) -> Image.Image:
    fg = (127, 140, 141, 255)  # muted gray-blue
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = size * 0.08
    d.ellipse([pad, pad, size - pad, size - pad], outline=fg, width=max(2, int(size * 0.07)))  # thin hollow ring
    return img


def icon_offline(size=64) -> Image.Image:
    fg = (120, 120, 130, 255)  # slate gray
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = size * 0.1
    d.ellipse([pad, pad, size - pad, size - pad], outline=fg, width=max(2, int(size * 0.06)))
    m = size / 2
    half = size * 0.16
    d.line([m - half, m, m + half, m], fill=fg, width=max(2, int(size * 0.08)))  # "off" dash, not "broken"
    return img


def icon_error(size=64) -> Image.Image:
    # Deliberately a SQUARE, not a circle: shape alone must separate "the
    # bridge is broken" from every legitimate state (offline included),
    # even in grayscale or at 16px where colour differences wash out.
    fg = (231, 76, 60, 255)  # red
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = size * 0.1
    d.rectangle([pad, pad, size - pad, size - pad], fill=fg)
    cx = size / 2
    d.rectangle([cx - size * 0.05, size * 0.2, cx + size * 0.05, size * 0.62], fill=(255, 255, 255, 255))
    r = size * 0.055
    d.ellipse([cx - r, size * 0.7 - r, cx + r, size * 0.7 + r], fill=(255, 255, 255, 255))
    return img


_PAUSE_OVERLAY = (25, 25, 25, 235)


def with_pause_overlay(img: Image.Image) -> Image.Image:
    img = img.copy()
    d = ImageDraw.Draw(img)
    size = img.size[0]
    bw, gap = size * 0.09, size * 0.05
    top, bot = size * 0.64, size * 0.92
    cx = size / 2
    d.rectangle([cx - gap - bw, top, cx - gap, bot], fill=_PAUSE_OVERLAY)
    d.rectangle([cx + gap, top, cx + gap + bw, bot], fill=_PAUSE_OVERLAY)
    return img


_ICON_BUILDERS = {
    "active": icon_active,
    "question": icon_question,
    "waiting": icon_waiting,
    "idle": icon_idle,
    "offline": icon_offline,
}


def build_icon(state: str, paused: bool) -> Image.Image:
    if state == "error":
        return icon_error()  # never overlay-modified: error must stay unmistakable
    img = _ICON_BUILDERS.get(state, icon_offline)()
    return with_pause_overlay(img) if paused else img


# ---------------------------------------------------------------------------
# Supervisor -- owns the worker thread + the state the tray displays
# ---------------------------------------------------------------------------

class BridgeSupervisor:
    def __init__(self, args):
        self.args = args
        self._lock = threading.Lock()
        self.snapshot: Optional[bridge.Snapshot] = None
        self.last_update_mono: Optional[float] = None
        self.error: Optional[str] = None
        self.paused = False
        self._stop_event: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None
        self._outputs: list = []
        self._script_writer = None
        self.restart_count = 0

        # Session-mode/pin: seeded from the persisted config if one exists
        # (see SESSION_CONFIG_PATH), falling back to whatever was passed on
        # the command line. Only meaningful in live mode -- --fake ignores
        # all of it, same as claude_usage_bridge.py itself.
        # Precedence: explicit CLI flag > persisted tray config > default.
        # args.session_mode/args.pin are None when the flag wasn't actually
        # typed (see claude_usage_bridge.parse_args) -- that's the signal
        # this resolves on. Getting this backwards is a nasty, invisible bug:
        # a mode picked from the tray menu weeks ago silently overriding a
        # flag someone just typed, with no way to tell from the terminal.
        cfg = load_session_config()
        explicit_mode = getattr(args, "session_mode", None)
        explicit_pin = getattr(args, "pin", None)
        if explicit_mode is not None:
            self.session_mode: str = explicit_mode
        elif cfg.get("session_mode"):
            self.session_mode = cfg["session_mode"]
        else:
            self.session_mode = bridge.SESSION_MODE_DEFAULT
        if self.session_mode not in bridge.VALID_SESSION_MODES:
            self.session_mode = bridge.SESSION_MODE_DEFAULT

        if explicit_pin is not None:
            self.pin_project: Optional[str] = explicit_pin
        elif "pin_project" in cfg:
            self.pin_project = cfg["pin_project"]
        else:
            self.pin_project = None

        # Pet: same precedence chain (explicit --pet > persisted > default).
        explicit_pet = getattr(args, "pet", None)
        if explicit_pet is not None:
            self.pet: str = explicit_pet
        else:
            self.pet = cfg.get("pet")
        if self.pet not in bridge.PET_IDS:
            self.pet = bridge.PET_DEFAULT

        self.live_sessions: list = []  # last on_sessions() result: [{'project','path','st'}, ...]
        self.usage_problem: Optional[str] = None  # last on_usage_problem() value
        self.login_ends_at: Optional[float] = None  # last on_login_ends() value
        # The day the "sign-in ends soon" warning last went out, persisted so
        # restarting the tray doesn't repeat it.
        self.login_warned_on: Optional[str] = cfg.get("login_warned_on")
        # Shared with the worker so a device tap and the tray's "Sign in"
        # item share one sign-in at a time. Survives worker restarts.
        self.login = bridge.LoginLauncher(bridge.resolve_login(args).own)

        self.start()

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            self.error = None
            self.snapshot = None
            self.last_update_mono = None
            self._stop_event = threading.Event()
        # Reflect the tray's current session_mode/pin as the worker's
        # starting point -- get_session_mode/get_pin_project below then keep
        # it in sync live, but this matters for the very first tick and for
        # any log line run_loop prints before the first callback poll.
        self.args.session_mode = self.session_mode
        self.args.pin = self.pin_project
        self.args.pet = self.pet
        try:
            self._outputs = bridge.build_outputs(self.args)
            self._script_writer = bridge.ScriptOutput(self.args.script) if self.args.script else None
        except Exception as e:
            with self._lock:
                self.error = f"failed to open outputs: {e}"
            tray_log(f"failed to open outputs: {e}")
            return
        t = threading.Thread(target=self._run, name="bridge-worker", daemon=True)
        self._thread = t
        t.start()
        tray_log(f"worker started (outputs={[o.describe() for o in self._outputs]}, "
                  f"session_mode={self.session_mode!r}, pin={self.pin_project!r})")

    def _run(self) -> None:
        try:
            bridge.run_loop(
                self.args, self._outputs, self._script_writer,
                on_snapshot=self._on_snapshot,
                stop_event=self._stop_event,
                should_emit=lambda: not self.paused,
                get_session_mode=self._get_session_mode,
                get_pin_project=self._get_pin_project,
                get_pet=self._get_pet,
                on_sessions=self._on_sessions,
                on_usage_problem=self._on_usage_problem,
                login_launcher=self.login,
                on_login_ends=self._on_login_ends,
            )
        except Exception:
            tb = traceback.format_exc()
            tray_log(f"bridge worker crashed:\n{tb}")
            last_line = next((l for l in reversed(tb.strip().splitlines()) if l.strip()), "worker crashed")
            with self._lock:
                self.error = last_line

    def _on_snapshot(self, snap: bridge.Snapshot) -> None:
        with self._lock:
            self.snapshot = snap
            self.last_update_mono = time.monotonic()

    def _on_sessions(self, sessions: list) -> None:
        with self._lock:
            self.live_sessions = sessions

    def _on_usage_problem(self, problem: Optional[str]) -> None:
        with self._lock:
            self.usage_problem = problem

    def get_usage_problem(self) -> Optional[str]:
        with self._lock:
            return self.usage_problem

    def get_auth_needed(self) -> bool:
        with self._lock:
            return bool(self.snapshot is not None and self.snapshot.au)

    def _on_login_ends(self, ends_at: Optional[float]) -> None:
        with self._lock:
            self.login_ends_at = ends_at

    def login_ending_in(self) -> Optional[float]:
        """Seconds until ClauDesk's login ends, once that is close enough to
        warn about; None otherwise, including when the date is unknown."""
        with self._lock:
            ends_at = self.login_ends_at
        if ends_at is None:
            return None
        left = ends_at - time.time()
        return left if 0 < left <= LOGIN_WARN_SECONDS else None

    def take_login_warning(self) -> Optional[tuple]:
        """The "sign-in ends soon" notification if one is due now, marking
        today as done. At most one a day, and none while a sign-in is needed
        or under way (those have their own notifications)."""
        left = self.login_ending_in()
        today = datetime.now().date().isoformat()
        if left is None or self.get_auth_needed() or self.login.in_progress or self.login_warned_on == today:
            return None
        self.login_warned_on = today
        self._save_session_config()
        return ("Claude sign-in ends soon",
                f"ClauDesk's sign-in ends in {describe_time_left(left)}. Right-click the tray icon and "
                "choose \"Sign in to Claude...\" to renew it.")

    def sign_in(self) -> None:
        # Only a flag: the worker's loop starts the CLI on its next tick.
        self.login.request("tray")

    def _get_session_mode(self) -> str:
        with self._lock:
            return self.session_mode

    def _get_pin_project(self) -> Optional[str]:
        with self._lock:
            return self.pin_project

    def _get_pet(self) -> str:
        with self._lock:
            return self.pet

    def get_live_sessions(self) -> list:
        with self._lock:
            return list(self.live_sessions)

    # -- session mode / pin (tray menu + persistence) -----------------------

    def set_session_mode(self, mode: str) -> None:
        if mode not in bridge.VALID_SESSION_MODES:
            return
        with self._lock:
            self.session_mode = mode
        self._save_session_config()
        tray_log(f"session mode -> {mode}")

    def set_pin(self, project: str) -> None:
        """Pinning a project also switches into pinned mode -- otherwise
        picking a project from the Pin submenu would silently do nothing
        unless the user separately flips the mode submenu too."""
        with self._lock:
            self.pin_project = project
            self.session_mode = "pinned"
        self._save_session_config()
        tray_log(f"pinned session -> {project!r} (mode=pinned)")

    def set_pet(self, pet: str) -> None:
        if pet not in bridge.PET_IDS:
            return
        with self._lock:
            self.pet = pet
        self._save_session_config()
        tray_log(f"pet -> {pet}")

    def _save_session_config(self) -> None:
        with self._lock:
            cfg = {"session_mode": self.session_mode, "pin_project": self.pin_project, "pet": self.pet}
            if self.login_warned_on:
                cfg["login_warned_on"] = self.login_warned_on
        save_session_config(cfg)

    def restart(self) -> None:
        self.restart_count += 1
        tray_log(f"restart requested (#{self.restart_count})")
        self.stop(join=True)
        self.start()

    def stop(self, join: bool = False) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if join and self._thread is not None:
            self._thread.join(timeout=5.0)

    def toggle_pause(self) -> None:
        with self._lock:
            self.paused = not self.paused
        tray_log("paused" if self.paused else "resumed")

    # -- health / display state ------------------------------------------

    def display_state(self):
        """-> (state, paused, tooltip_lines). state is one of the four
        protocol states or 'error'."""
        with self._lock:
            snap = self.snapshot
            last = self.last_update_mono
            err = self.error
            paused = self.paused
        alive = self._thread is not None and self._thread.is_alive()
        stopped_on_purpose = self._stop_event is not None and self._stop_event.is_set()

        if err:
            return "error", paused, [f"Bridge error: {err}"]

        if not alive and not stopped_on_purpose:
            return "error", paused, ["Bridge worker thread stopped unexpectedly"]

        serial_down = any(
            isinstance(o, bridge.SerialOutput) and o.ser is None for o in self._outputs
        )
        if serial_down:
            port = next((o.port_name for o in self._outputs if isinstance(o, bridge.SerialOutput)), "?")
            return "error", paused, [f"Serial port {port} disconnected -- retrying"]

        if last is None:
            return "offline", paused, ["Waiting for the bridge worker to produce data..."]

        age = time.monotonic() - last
        if age > STALE_AFTER_SECONDS:
            return "error", paused, [f"No update in {int(age)}s -- worker may be stuck"]

        lines = []
        if snap is not None:
            h5 = f"{snap.h5}%" if snap.h5 >= 0 else "?"
            wk = f"{snap.wk}%" if snap.wk >= 0 else "?"
            # snap.st=="offline" here means the link is fine but the bridge found
            # no live session -- distinct from the "error" branches above (which
            # cover an actually broken/disconnected link), so say so plainly
            # instead of the generic "State: offline" that reads like a fault.
            if snap.st == "offline":
                lines.append("No live Claude Code session found")
            else:
                lines.append(f"State: {snap.st}")
            lines.append(f"ctx {snap.ctx}%  5h {h5}  wk {wk}")
            problem = self.get_usage_problem()
            if problem:
                lines.append(f"Usage: {problem}")
            lines.append(f"Updated {age:.0f}s ago")
        state = snap.st if snap is not None else "offline"
        return state, paused, lines


# ---------------------------------------------------------------------------
# Autostart -- a .lnk in shell:startup pointing at pythonw.exe. No new
# dependency: shells out to PowerShell's WScript.Shell COM object.
# ---------------------------------------------------------------------------

def _win_cmdline_quote(arg: str) -> str:
    """Quote one argument for a Windows command line (what a .lnk's
    Arguments string is parsed as) -- distinct from PowerShell quoting."""
    if arg and not re.search(r'[\s"]', arg):
        return arg
    return '"' + arg.replace('"', '\\"') + '"'


def _ps_quote(s: str) -> str:
    """Quote one string as a single-quoted PowerShell literal."""
    return "'" + s.replace("'", "''") + "'"


def startup_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise RuntimeError("APPDATA environment variable not set")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


class AutostartManager:
    def __init__(self, argv: list):
        self.argv = list(argv)
        self.shortcut_path = startup_dir() / SHORTCUT_NAME

    def is_enabled(self) -> bool:
        return self.shortcut_path.exists()

    def _pythonw(self) -> str:
        exe = Path(sys.executable)
        if exe.name.lower() != "pythonw.exe":
            candidate = exe.with_name("pythonw.exe")
            if candidate.exists():
                return str(candidate)
        return str(exe)

    def enable(self) -> None:
        target = self._pythonw()
        script = str(Path(__file__).resolve())
        args_str = " ".join(_win_cmdline_quote(a) for a in ([script] + self.argv))
        working_dir = str(Path(__file__).resolve().parent)
        ps = (
            f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut({_ps_quote(str(self.shortcut_path))}); "
            f"$s.TargetPath = {_ps_quote(target)}; "
            f"$s.Arguments = {_ps_quote(args_str)}; "
            f"$s.WorkingDirectory = {_ps_quote(working_dir)}; "
            f'$s.Description = "Claude Usage Bridge tray"; '
            f"$s.Save()"
        )
        self._run_powershell(ps)
        tray_log(f"autostart enabled -> {self.shortcut_path} ({target} {args_str})")

    def disable(self) -> None:
        if self.shortcut_path.exists():
            self.shortcut_path.unlink()
        tray_log(f"autostart disabled ({self.shortcut_path} removed)")

    def toggle(self) -> None:
        try:
            if self.is_enabled():
                self.disable()
            else:
                self.enable()
        except Exception as e:
            tray_log(f"autostart toggle failed: {e}")

    @staticmethod
    def _run_powershell(script: str) -> None:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(f"powershell exited {result.returncode}: {result.stderr.strip()}")


# ---------------------------------------------------------------------------
# Menu / tooltip
# ---------------------------------------------------------------------------

# "offline"/"error" both sound like a fault, but only "error" is one -- see
# BridgeSupervisor.display_state(). Distinct header text so the title alone
# (all that shows in a taskbar hover before the detail lines) says which.
STATE_HEADER_LABELS = {"offline": "NO SESSION", "error": "CAN'T CONNECT"}


def build_tooltip(state: str, paused: bool, lines: list) -> str:
    label = STATE_HEADER_LABELS.get(state, state.upper())
    header = f"{APP_NAME} - {label}" + (" [PAUSED]" if paused else "")
    text = header if not lines else header + "\n" + "\n".join(lines)
    return text[:127]  # Windows NOTIFYICONDATA tip cap


def open_path(path: Path) -> None:
    try:
        os.startfile(str(path))  # noqa: S606 -- Windows-only tray tool by design
    except OSError as e:
        tray_log(f"could not open {path}: {e}")


SESSION_MODE_LABELS = {
    "priority": "Priority (needs attention)",
    "rotate": "Rotate",
    "pinned": "Pinned",
}


def build_session_mode_menu(sup: BridgeSupervisor) -> "pystray.Menu":
    def make_setter(mode):
        def _set(icon, item):
            sup.set_session_mode(mode)
        return _set

    def make_checker(mode):
        def _checked(item):
            return sup.session_mode == mode
        return _checked

    return pystray.Menu(*[
        pystray.MenuItem(SESSION_MODE_LABELS[mode], make_setter(mode), checked=make_checker(mode), radio=True)
        for mode in bridge.VALID_SESSION_MODES
    ])


def build_pet_menu(sup: BridgeSupervisor) -> "pystray.Menu":
    def make_setter(pet):
        def _set(icon, item):
            sup.set_pet(pet)
        return _set

    def make_checker(pet):
        def _checked(item):
            return sup.pet == pet
        return _checked

    return pystray.Menu(*[
        pystray.MenuItem(pet.capitalize(), make_setter(pet), checked=make_checker(pet), radio=True)
        for pet in bridge.PET_IDS
    ])


def build_pin_menu(sup: BridgeSupervisor) -> "pystray.Menu":
    """A dynamic submenu: pystray accepts a single callable (returning an
    iterable of MenuItem) in place of a fixed item list, re-evaluated each
    time the menu is opened -- this is what keeps the list of pinnable
    projects in sync with sup.live_sessions (fed by run_loop's on_sessions
    callback) without rebuilding the whole tray menu on every tick."""

    def make_on_click(p):
        # A real closure, not a default-arg trick: pystray's MenuItem
        # inspects the action callable's __code__.co_argcount and demands
        # *exactly* 2 (icon, item) -- co_argcount counts declared params
        # regardless of defaults, so `def f(icon, item, p=p)` (3 params)
        # raises ValueError even though the 3rd is optional. This factory
        # keeps the returned function's signature to exactly (icon, item).
        def _click(icon, item):
            sup.set_pin(p)
        return _click

    def make_is_checked(p):
        def _checked(item):
            return sup.session_mode == "pinned" and sup.pin_project == p
        return _checked

    def _items():
        sessions = sup.get_live_sessions()
        if not sessions:
            yield pystray.MenuItem("(no live sessions found)", None, enabled=False)
            return
        for s in sessions:
            proj = s["project"]
            yield pystray.MenuItem(f"{proj}  [{s['st']}]", make_on_click(proj), checked=make_is_checked(proj), radio=True)

    return pystray.Menu(_items)


def build_menu(sup: BridgeSupervisor, autostart: AutostartManager) -> "pystray.Menu":
    def status_line(idx):
        def _get(item):
            _, _, lines = sup.display_state()
            return lines[idx] if idx < len(lines) else ""
        return _get

    def header_line(item):
        state, paused, _ = sup.display_state()
        return f"Status: {state.upper()}" + (" (paused)" if paused else "")

    def session_line(item):
        label = SESSION_MODE_LABELS.get(sup.session_mode, sup.session_mode)
        if sup.session_mode == "pinned" and sup.pin_project:
            label += f": {sup.pin_project}"
        return f"Session: {label}"

    def pause_label(item):
        return "Resume emitting" if sup.paused else "Pause emitting"

    def on_pause(icon, item):
        sup.toggle_pause()

    def on_restart(icon, item):
        sup.restart()

    def on_open_log(icon, item):
        out = getattr(sup.args, "out", None)
        open_path(Path(out).resolve() if out else LOG_PATH)

    def open_log_label(item):
        out = getattr(sup.args, "out", None)
        return "Open feed file" if out else "Open log file"

    def autostart_checked(item):
        return autostart.is_enabled()

    def on_autostart(icon, item):
        autostart.toggle()

    def on_quit(icon, item):
        tray_log("quit requested")
        sup.stop(join=False)
        icon.stop()

    def auth_needed(item):
        return sup.get_auth_needed()

    def on_sign_in(icon, item):
        # Also the default (left-click) action, which fires whether or not
        # the item is visible -- so only act when sign-in is actually needed.
        if sup.get_auth_needed():
            sup.sign_in()

    # A separate item for signing in while the old login still works, so that
    # a left click doesn't start one: only the default item gets left clicks.
    def early_sign_in_visible(item):
        return not sup.get_auth_needed() and (
            sup.login_ending_in() is not None or sup.login.state in SIGN_IN_LABELS)

    def on_early_sign_in(icon, item):
        sup.sign_in()

    def sign_in_label(item):
        return SIGN_IN_LABELS.get(sup.login.state, "Sign in to Claude...")

    def sign_in_enabled(item):
        return not sup.login.in_progress

    def failure_line(item):
        return f"Last try: {sup.login.detail}"

    def failure_visible(item):
        return sup.login.state == bridge.LOGIN_FAILED

    return pystray.Menu(
        pystray.MenuItem(sign_in_label, on_sign_in, default=True, visible=auth_needed, enabled=sign_in_enabled),
        pystray.MenuItem(sign_in_label, on_early_sign_in, visible=early_sign_in_visible, enabled=sign_in_enabled),
        pystray.MenuItem(failure_line, None, enabled=False, visible=failure_visible),
        pystray.MenuItem(header_line, None, enabled=False),
        pystray.MenuItem(status_line(0), None, enabled=False),
        pystray.MenuItem(status_line(1), None, enabled=False),
        pystray.MenuItem(status_line(2), None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(session_line, None, enabled=False),
        pystray.MenuItem("Session mode", build_session_mode_menu(sup)),
        pystray.MenuItem("Pin session", build_pin_menu(sup)),
        pystray.MenuItem("Pet", build_pet_menu(sup)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(pause_label, on_pause),
        pystray.MenuItem("Restart bridge worker", on_restart),
        pystray.MenuItem(open_log_label, on_open_log),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Start with Windows", on_autostart, checked=autostart_checked),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", on_quit),
    )


# ---------------------------------------------------------------------------
# Ticker -- polls supervisor state and updates the icon/tooltip
# ---------------------------------------------------------------------------

def usage_notification(prev: Optional[str], cur: Optional[str],
                       auth_needed: bool = False, prev_auth_needed: bool = False) -> Optional[tuple]:
    """(title, message) for a Windows notification when usage data goes
    away or comes back, else None. Fires on the transitions only: a problem
    whose wording changes while it persists (e.g. its minute count) isn't
    news, and repeating it would train you to ignore it. `auth_needed`
    (UsagePoller.auth_needed) swaps in a sign-in prompt: pystray's balloon
    can't carry a button, so it points at the tray icon instead. It also
    fires when an existing (network) problem turns into a sign-in one."""
    if cur and auth_needed and not (prev and prev_auth_needed):
        return ("Claude sign-in needed",
                "Click the tray icon (or tap the display) to sign in again.")
    if cur and not prev:
        return ("Claude usage rings unavailable", cur)
    if prev and not cur:
        return ("Claude usage rings are back", "5-hour and weekly usage are updating again.")
    return None


SIGN_IN_LABELS = {
    bridge.LOGIN_OPENING: "Signing in: opening your browser...",
    bridge.LOGIN_WAITING: "Signing in: finish in your browser",
    bridge.LOGIN_FAILED: "Sign-in failed - try again...",
}


def describe_time_left(seconds: float) -> str:
    hours = int(seconds // 3600)
    if hours < 1:
        return "less than an hour"
    if hours < 48:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{hours // 24} days"


def login_notification(prev: str, cur: str, detail: str = "", auth_needed: bool = True) -> Optional[tuple]:
    """(title, message) when a sign-in moves on to a stage worth telling
    someone about, else None. Takes LoginLauncher states. Clicking the icon
    or tapping the display only starts a sign-in while one is needed; an
    early one (auth_needed False) is retried from the menu."""
    if cur == prev:
        return None
    if cur == bridge.LOGIN_WAITING:
        return ("Finish signing in to Claude",
                "Your browser should have opened. To start over, close the sign-in window first.")
    if cur == bridge.LOGIN_OK:
        return ("Signed in to Claude", "ClauDesk is signed in again.")
    if cur == bridge.LOGIN_FAILED:
        return ("Claude sign-in failed", f"{detail or 'It did not finish'}. "
                + ("Click the tray icon (or tap the display) to try again." if auth_needed
                   else "Right-click the tray icon to try again."))
    return None


def ticker_loop(icon: "pystray.Icon", sup: BridgeSupervisor, stop_event: threading.Event) -> None:
    last_key = None
    last_problem: Optional[str] = None
    last_auth = False
    last_login = sup.login.state
    while not stop_event.is_set():
        problem = sup.get_usage_problem()
        auth = sup.get_auth_needed()
        login = sup.login.state
        notes = [login_notification(last_login, login, sup.login.detail, auth),
                 usage_notification(last_problem, problem, auth, last_auth),
                 sup.take_login_warning()]
        if login == bridge.LOGIN_OK and problem is None:
            notes[1] = None  # "signed in" already says the rings are back
        for note in filter(None, notes):
            tray_log(f"notify: {note[0]}: {note[1]}")
            try:
                icon.notify(note[1], note[0])
            except Exception as e:
                tray_log(f"ticker: notification failed: {e}")
        last_login = login
        last_problem = problem
        last_auth = auth

        state, paused, lines = sup.display_state()
        try:
            icon.icon = build_icon(state, paused)
            icon.title = build_tooltip(state, paused, lines)
        except Exception as e:
            tray_log(f"ticker: icon update failed: {e}")
        key = (state, paused)
        if key != last_key:
            tray_log(f"icon -> {state}{' (paused)' if paused else ''}")
            last_key = key
        stop_event.wait(1.0)


def run_tray(sup: BridgeSupervisor, autostart: AutostartManager) -> None:
    menu = build_menu(sup, autostart)
    state, paused, _ = sup.display_state()
    icon = pystray.Icon(APP_NAME, build_icon(state, paused), APP_NAME, menu)

    stop_ticker = threading.Event()

    def setup(icon):
        icon.visible = True
        threading.Thread(target=ticker_loop, args=(icon, sup, stop_ticker), daemon=True).start()

    icon.run(setup=setup)
    stop_ticker.set()


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    log_file = ensure_safe_stdio()
    tray_log(f"starting, argv={argv}")

    args = bridge.parse_args(argv)  # exits(2) with a usage message on bad flags

    sup = BridgeSupervisor(args)
    autostart = AutostartManager(argv)

    try:
        run_tray(sup, autostart)
    finally:
        sup.stop(join=True)
        tray_log("shut down")
        if log_file is not None:
            try:
                log_file.flush()
            except Exception:
                pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
