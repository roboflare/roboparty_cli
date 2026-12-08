"""curses-based interactive mode for roboparty_cli."""

from __future__ import annotations

import curses
import time

from .commands import COMMAND_TREE
from .errors import CliError
from .session import Session

JOG_KEYS = {
    "w": "forward", "W": "forward", curses.KEY_UP: "forward",
    "s": "back", "S": "back", curses.KEY_DOWN: "back",
    "a": "left", "A": "left", curses.KEY_LEFT: "left",
    "d": "right", "D": "right", curses.KEY_RIGHT: "right",
}

RECONNECT_INTERVAL = 5.0
# The server revokes control 500ms after the last control frame; this is the
# floor between the TUI's attempts to take it back while a key is held.
LEASE_REACQUIRE_INTERVAL = 1.0


def _key_name(key):
    if isinstance(key, str):
        return key
    return "key:{}".format(key)


def jog_direction_for_key(key):
    return JOG_KEYS.get(key)


def complete_input(text, tree=None):
    """Complete the current command token and return (text, matches)."""
    tree = COMMAND_TREE if tree is None else tree
    stripped = text.lstrip()
    parts = stripped.split(None, 1)
    if not parts:
        return text, sorted(tree)
    head = parts[0]
    if len(parts) == 1:
        matches = sorted(name for name in tree if name.startswith(head))
        if len(matches) == 1:
            return matches[0] + " ", [matches[0]]
        return text, matches
    tail = parts[1]
    options = tree.get(head, [])
    tail_head = tail.split()[-1] if tail.strip() else ""
    matches = sorted(option for option in options if option.startswith(tail_head))
    if len(matches) == 1:
        prefix = tail.rsplit(" ", 1)[0] + " " if " " in tail else ""
        return "{} {}{}".format(head, prefix, matches[0]) + " ", [matches[0]]
    return text, matches


class LineEditor:
    """Minimal single-line editor with history and Tab completion."""

    def __init__(self, log=None):
        self.text = ""
        self.history = []
        self.index = 0
        self.log = log if log is not None else []

    def handle_key(self, key):
        if key in (curses.KEY_UP,):
            if self.history:
                self.index = max(0, self.index - 1)
                self.text = self.history[self.index]
            return None
        if key in (curses.KEY_DOWN,):
            if self.history:
                self.index = min(len(self.history), self.index + 1)
                self.text = self.history[self.index] if self.index < len(self.history) else ""
            return None
        if key == curses.KEY_BACKSPACE or key in (8, 127):
            self.text = self.text[:-1]
            return None
        if key == "\t":
            self.text, matches = complete_input(self.text)
            if len(matches) > 1:
                self.log.append("completions: " + ", ".join(matches))
            return None
        if key in ("\n", "\r"):
            value = self.text.strip()
            if value:
                self.history.append(value)
            self.text = ""
            self.index = len(self.history)
            return value
        if isinstance(key, str) and key.isprintable():
            self.text += key
        return None


class TuiApp:
    def __init__(self, config, session, initial_error=None):
        self.config = config
        self.session = session
        self.session.output = self.append_log
        self.initial_error = initial_error
        self.mode = "cmd"
        self.running = True
        self.log = []
        self.editor = LineEditor(self.log)
        self.jog_direction = None
        self.last_key = None
        self.last_key_time = 0.0
        self.last_reconnect = 0.0
        self.last_lease_retry = 0.0
        self.screen = None
        if initial_error:
            self.log.append("lease: {} (run 'lease acquire' to retry)".format(initial_error))

    def append_log(self, message):
        if isinstance(message, (dict, list)):
            import json
            message = json.dumps(message, ensure_ascii=False)
        self.log.append(str(message))
        if len(self.log) > 200:
            del self.log[:len(self.log) - 200]

    # -- input ---------------------------------------------------------
    def handle_key(self, key):
        if key in (-1, None):
            if (self.mode == "jog" and self.jog_direction
                    and time.monotonic() - self.last_key_time > 0.15):
                self.stop_jog()
            return
        if key in (3, "\x03"):  # Ctrl-C
            self.running = False
            return
        if key in (curses.KEY_F1, 27):
            self.toggle_mode()
            return
        if self.mode == "jog":
            self.handle_jog_key(key)
            return
        value = self.editor.handle_key(key)
        if value is not None:
            self.submit(value)

    def toggle_mode(self):
        self.stop_jog()
        self.mode = "jog" if self.mode == "cmd" else "cmd"
        self.last_key = None

    def handle_jog_key(self, key):
        direction = jog_direction_for_key(key)
        if direction:
            if self.jog_direction != direction:
                self.jog_direction = direction
                self.session.start_jog(direction)
            self.last_key = key
            self.last_key_time = time.monotonic()
            return
        if key == self.last_key:
            return
        self.last_key = key
        if key == "e":
            self.run_command("estop")
        elif key == "E":
            self.run_command("estop-clear")
        elif key in ("q", "Q"):
            self.running = False

    def stop_jog(self):
        if self.jog_direction:
            self.jog_direction = None
            self.session.stop_jog()

    def submit(self, text):
        command = text.split(None, 1)[0] if text else ""
        if command in ("exit", "quit"):
            self.running = False
            return
        if command == "clear":
            self.log.clear()
            return
        self.run_command(text)

    def run_command(self, text):
        if text.split(None, 1)[0] == "board" and self.screen is not None:
            curses.endwin()
            try:
                self.session.dispatch(text, out=self.append_log)
            except Exception as exc:
                self.append_log("error: {}".format(exc))
            finally:
                self.screen.refresh()
            return
        try:
            self.session.dispatch(text, out=self.append_log)
        except CliError as exc:
            self.append_log("error: {}".format(exc))
        except Exception as exc:
            self.append_log("error: {}".format(exc))

    # -- rendering -----------------------------------------------------
    @staticmethod
    def _write(screen, y, x, text, width):
        if width <= 0:
            return
        screen.addnstr(y, x, str(text), width - 1)

    def _panel(self, y, x, height, width, title):
        if height < 3 or width < 8:
            return None, 0, 0
        window = curses.newwin(height, width, y, x)
        window.box()
        self._write(window, 0, 2, " {} ".format(title), width - 4)
        return window, height - 2, width - 2

    def render(self):
        screen = self.screen
        height, width = screen.getmaxyx()
        screen.erase()
        if self.session.leased:
            lease = "acquired"
        else:
            # "lost" tells the operator the server revoked control, which is not
            # the same as never having asked for it.
            lease = "lost" if self.session.lease_requested else "released"
        pin = self.config.tls_pin or "-"
        status = ("roboparty {} | {} | {} | lease={} | pin={} | mode={}".format(
            self.config.host, self.config.transport, self.config.port,
            lease, pin[:12], self.mode.upper()))
        if self.session.last_error:
            status += " | error={}".format(self.session.last_error)
        self._write(screen, 0, 0, status, width)

        panel_y, panel_h = 1, max(3, height - 3)
        left_w = max(20, int(width * 0.58))
        right_x = left_w + 1
        right_w = max(10, width - right_x - 1)

        window, inner_h, inner_w = self._panel(panel_y, 0, panel_h, left_w, "commands")
        if window:
            visible = list(self.log[-(inner_h - 1):])
            for row, line in enumerate(visible):
                self._write(window, 1 + row, 1, line, inner_w)
            prompt_row = inner_h
            self._write(window, prompt_row, 1, "> " + self.editor.text if self.mode == "cmd" else "> [jog mode]", inner_w)
            window.refresh()

        window, inner_h, inner_w = self._panel(panel_y, right_x, panel_h, right_w, "telemetry")
        if window:
            rows = self._telemetry_rows()
            for row, line in enumerate(rows[:inner_h]):
                self._write(window, 1 + row, 1, line, inner_w)
            window.refresh()

        help_text = ("F1/Esc mode | Tab complete | Up/Down history | Enter run | exit"
                     if self.mode == "cmd" else
                     "WASD/arrows move | E estop | Shift+E clear | F1/Esc command | q quit")
        self._write(screen, height - 1, 0, help_text, width)
        screen.refresh()

    def _telemetry_rows(self):
        data = self.session.telemetry_snapshot()
        rows = []
        battery = data.get("battery")
        if battery:
            rows.append("battery: {:.1f}V {:.1f}A soc {:.0f}% {:.1f}C".format(
                battery.get("voltage", 0), battery.get("current", 0),
                battery.get("soc", 0), battery.get("temp", 0)))
        imu = data.get("imu")
        if imu:
            quat = imu.get("quat", [])
            ang = imu.get("ang_vel", [])
            rows.append("imu quat: {}".format(",".join("{:.2f}".format(v) for v in quat)))
            rows.append("imu gyro: {}".format(",".join("{:.2f}".format(v) for v in ang)))
        motors = data.get("motors")
        if motors:
            ids = motors.get("id", [])
            errors = motors.get("error", [])
            bad = [i for i, value in zip(ids, errors) if value]
            rows.append("motors: {} reporting, errors: {}".format(len(ids), bad[:8] or "none"))
        if not rows:
            rows.append("waiting for telemetry...")
        return rows

    # -- main loop -----------------------------------------------------
    def _recover(self):
        """Repair a dropped session or a revoked lease."""
        if self.session.disconnected:
            self._reconnect()
            return
        self._recover_lease()

    def _reconnect(self):
        """Reconnect after the server dropped the session (e.g. an expired JWT)."""
        now = time.monotonic()
        if now - self.last_reconnect < RECONNECT_INTERVAL:
            return
        self.last_reconnect = now
        was_leased = self.session.leased
        try:
            self.session.reconnect()
        except Exception as exc:  # keep the TUI alive and retry later
            self.append_log("reconnect failed: {} (will retry)".format(exc))
            return
        suffix = " and re-acquired the lease" if was_leased else ""
        self.append_log("reconnected{}".format(suffix))

    def _recover_lease(self):
        """Take control back when the server revoked it during a held movement.

        rp_server answers control frames with LEASE_REQUIRED once ``input_timeout_s``
        (500ms) passes without input, even though the socket is still up. Only the
        operator's input asks for control again, so an idle TUI never steals it.
        """
        session = self.session
        if session.leased or not session.lease_requested or not self.jog_direction:
            return
        now = time.monotonic()
        if now - self.last_lease_retry < LEASE_REACQUIRE_INTERVAL:
            return
        self.last_lease_retry = now
        try:
            session.acquire()
        except CliError as exc:
            self.append_log("lease: {}".format(exc))

    def run(self, screen):
        self.screen = screen
        screen.nodelay(True)
        screen.keypad(True)
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        while self.running:
            self._recover()
            key = screen.getch()
            self.handle_key(key)
            self.render()
            time.sleep(0.05)
        self.stop_jog()


def run(config):
    session = Session(config).open(acquire=False)
    initial_error = None
    try:
        session.acquire()
    except CliError as exc:
        initial_error = str(exc)
    app = TuiApp(config, session, initial_error=initial_error)
    try:
        curses.wrapper(app.run)
    finally:
        session.close()
    return 0
