import curses

import pytest

from roboparty_cli import tui as tui_module
from roboparty_cli.config import Config
from roboparty_cli.errors import UsageError
from roboparty_cli.tui import LineEditor, TuiApp, _key_name, complete_input, jog_direction_for_key


class FakeSession:
    def __init__(self, failure=None, acquire_error=None, reconnect_error=None):
        self.config = Config()
        self.leased = False
        self.lease_requested = False
        self.stop_latched = False
        self.last_error = None
        self.telemetry = {}
        self.calls = []
        self.output = print
        self.failure = failure
        self.acquire_error = acquire_error
        self.reconnect_error = reconnect_error
        self.disconnected = False
        self.reconnects = 0
        self.closed = False

    def open(self, acquire=False):
        if acquire:
            self.acquire()
        return self

    def acquire(self):
        if self.acquire_error:
            raise self.acquire_error
        self.leased = True
        self.lease_requested = True

    def release(self):
        self.leased = False
        self.lease_requested = False

    def reconnect(self):
        self.reconnects += 1
        if self.reconnect_error:
            raise self.reconnect_error
        self.disconnected = False
        return self

    def close(self):
        self.closed = True

    def telemetry_snapshot(self):
        return dict(self.telemetry)

    def start_jog(self, direction):
        self.calls.append(("jog", direction))

    def stop_jog(self):
        self.calls.append(("stop",))

    def dispatch(self, text, out=None):
        self.calls.append(("dispatch", text))
        if self.failure:
            raise self.failure
        return 0


class FakeWindow:
    def __init__(self):
        self.lines = []
        self.refreshed = 0
        self.boxed = 0

    def box(self):
        self.boxed += 1

    def addnstr(self, y, x, text, width):
        self.lines.append((y, x, str(text)[:width]))

    def refresh(self):
        self.refreshed += 1


class FakeScreen(FakeWindow):
    def __init__(self, height=24, width=80, keys=()):
        super().__init__()
        self.height = height
        self.width = width
        self.keys = iter(keys)
        self.nodelay_value = None
        self.keypad_value = None
        self.erased = 0

    def getmaxyx(self):
        return self.height, self.width

    def erase(self):
        self.erased += 1

    def nodelay(self, value):
        self.nodelay_value = value

    def keypad(self, value):
        self.keypad_value = value

    def getch(self):
        return next(self.keys, 3)


@pytest.fixture
def fake_screen(monkeypatch):
    windows = []

    def newwin(*args):
        window = FakeWindow()
        windows.append(window)
        return window

    monkeypatch.setattr(curses, "newwin", newwin)
    monkeypatch.setattr(curses, "curs_set", lambda value: None)
    monkeypatch.setattr(curses, "endwin", lambda: None)
    monkeypatch.setattr(tui_module.time, "sleep", lambda seconds: None)
    return windows


def test_key_names_and_completion_edges():
    assert _key_name("w") == "w"
    assert _key_name(curses.KEY_UP) == "key:{}".format(curses.KEY_UP)
    assert complete_input("   ")[1] == sorted(tui_module.COMMAND_TREE)
    assert complete_input("mov")[0] == "move "
    assert complete_input("zzz")[1] == []
    assert complete_input("m", {"move": [], "motors": []})[1] == ["motors", "move"]
    assert complete_input("move f", {"move": ["forward", "foo"]})[1] == ["foo", "forward"]
    assert complete_input("move go forward", {"move": ["forward"]})[0] == "move go forward "
    assert jog_direction_for_key("w") == "forward"
    assert jog_direction_for_key(curses.KEY_LEFT) == "left"
    assert jog_direction_for_key("z") is None


def test_line_editor_history_backspace_and_tab_completion():
    fresh = LineEditor()
    assert fresh.handle_key(curses.KEY_UP) is None
    assert fresh.handle_key(curses.KEY_DOWN) is None
    fresh.text = "mov"
    fresh.handle_key("\t")
    assert fresh.text == "move "

    editor = LineEditor()
    assert editor.handle_key("h") is None
    assert editor.handle_key("i") is None
    assert editor.handle_key("\n") == "hi"
    assert editor.text == ""
    assert editor.handle_key(curses.KEY_UP) is None
    assert editor.text == "hi"
    assert editor.handle_key(curses.KEY_DOWN) is None
    assert editor.text == ""
    assert editor.handle_key(curses.KEY_DOWN) is None
    assert editor.handle_key("a") is None
    assert editor.handle_key(8) is None
    assert editor.text == ""
    assert editor.handle_key(curses.KEY_BACKSPACE) is None
    editor.text = ""
    editor.handle_key("\t")
    assert any("completions:" in line for line in editor.log)
    assert editor.handle_key("\r") == ""
    assert editor.handle_key(object()) is None


def test_real_session_dispatch_contract_matches_tui_calls():
    """The TUI passes `out=`; guard the real Session signature, not a wider double."""
    from roboparty_cli.session import Session

    session = Session(Config())
    app = TuiApp(Config(), session)
    assert session.output == app.append_log

    assert session.dispatch("help") == 0
    assert any("commands:" in line for line in app.log)

    assert session.dispatch("lease status", out=app.append_log) == 0
    assert any("released" in line for line in app.log)


def test_tui_initial_error_log_trim_and_key_handling():
    session = FakeSession()
    app = TuiApp(session.config, session, initial_error="busy")
    app.handle_key(-1)
    assert "lease: busy" in app.log[0]
    app.append_log({"type": "error", "code": "BOOM"})
    assert '"code": "BOOM"' in app.log[-1]
    for index in range(205):
        app.append_log(str(index))
    assert len(app.log) == 200 and app.log[0] == "5"

    app.handle_key(3)
    assert app.running is False
    app.running = True
    app.handle_key(27)
    assert app.mode == "jog"
    app.handle_key("w")
    app.handle_key("w")
    assert session.calls.count(("jog", "forward")) == 1
    app.last_key_time = 0
    app.handle_key(-1)
    assert session.calls[-1] == ("stop",)
    app.handle_key("e")
    app.handle_key("E")
    assert ("dispatch", "estop") in session.calls
    assert ("dispatch", "estop-clear") in session.calls
    app.handle_key("x")
    app.handle_key("x")
    app.handle_key("q")
    assert app.running is False


def test_tui_command_submission_and_dispatch_errors():
    session = FakeSession()
    app = TuiApp(session.config, session)
    for key in "lease status":
        app.handle_key(key)
    app.handle_key("\n")
    assert ("dispatch", "lease status") in session.calls

    app.append_log("keep me")
    app.submit("clear")
    assert app.log == []

    for key in "exit":
        app.handle_key(key)
    app.handle_key("\r")
    assert app.running is False

    failures = [UsageError("usage failed"), ValueError("other failure")]
    for failure in failures:
        failing = FakeSession(failure=failure)
        failing_app = TuiApp(failing.config, failing)
        failing_app.submit("reset")
        assert any("error:" in line for line in failing_app.log)


def test_board_command_suspends_curses_screen(fake_screen):
    session = FakeSession(failure=RuntimeError("script failed"))
    app = TuiApp(session.config, session)
    app.screen = FakeScreen()
    app.run_command("board motors")
    assert app.screen.refreshed == 1
    assert any("script failed" in line for line in app.log)


def test_render_handles_panels_telemetry_and_small_screens(fake_screen, monkeypatch):
    session = FakeSession()
    session.leased = True
    session.last_error = "offline"
    session.telemetry = {
        "battery": {"voltage": 12.0, "current": 1.0, "soc": 80, "temp": 30},
        "imu": {"quat": [1, 0, 0, 0], "ang_vel": [0.1, 0.2, 0.3]},
        "motors": {"id": [1, 2], "error": [0, 7]},
    }
    app = TuiApp(Config(tls_pin="SHA256:AA"), session, initial_error="busy")
    app.append_log("hello")
    app.screen = FakeScreen(width=160)
    app.render()
    status = app.screen.lines[0][2]
    assert "lease=acquired" in status and "offline" in status
    assert "SHA256:AA" in status
    panel_lines = [text for window in fake_screen for _, _, text in window.lines]
    assert any("battery:" in text for text in panel_lines)
    assert any("imu quat:" in text for text in panel_lines)
    assert any("motors:" in text for text in panel_lines)
    assert app.screen.refreshed == 1

    app.screen = FakeScreen(height=2, width=5)
    app.render()
    assert app.screen.refreshed == 1

    monkeypatch.setattr(app, "_panel", lambda *args: (None, 0, 0))
    app.screen = FakeScreen()
    app.render()
    assert app.screen.refreshed == 1

    TuiApp._write(app.screen, 0, 0, "text", 0)
    assert TuiApp._panel(app, 0, 0, 2, 5, "x")[0] is None

    app.mode = "jog"
    app.jog_direction = None
    app.screen = FakeScreen()
    app.render()
    assert any("WASD/arrows" in text for _, _, text in app.screen.lines)

    empty = TuiApp(Config(), FakeSession())
    assert empty._telemetry_rows() == ["waiting for telemetry..."]

    idle = TuiApp(Config(), FakeSession())
    idle.screen = FakeScreen()
    idle.render()
    assert "lease=released" in idle.screen.lines[0][2]

    lost = TuiApp(Config(), FakeSession())
    lost.session.lease_requested = True
    lost.screen = FakeScreen()
    lost.render()
    assert "lease=lost" in lost.screen.lines[0][2]


def test_recover_reconnects_after_a_dropped_session(monkeypatch):
    session = FakeSession()
    app = TuiApp(Config(), session)

    app._recover()
    assert session.reconnects == 0

    session.disconnected = True
    monkeypatch.setattr(tui_module.time, "monotonic", lambda: 100.0)
    app._recover()
    assert session.reconnects == 1
    assert any("reconnected" in line for line in app.log)

    session.disconnected = True
    app._recover()
    assert session.reconnects == 1, "attempts must be throttled"

    monkeypatch.setattr(tui_module.time, "monotonic", lambda: 200.0)
    session.leased = True
    app._recover()
    assert session.reconnects == 2
    assert any("re-acquired the lease" in line for line in app.log)

    failing = FakeSession(reconnect_error=UsageError("lease busy"))
    failing.disconnected = True
    failing_app = TuiApp(Config(), failing)
    monkeypatch.setattr(tui_module.time, "monotonic", lambda: 300.0)
    failing_app._recover()
    assert any("reconnect failed" in line for line in failing_app.log)


def test_recover_takes_the_lease_back_only_while_a_movement_is_held(monkeypatch):
    """The server revokes control 500ms after the last control frame (N1)."""
    session = FakeSession()
    app = TuiApp(Config(), session)
    # Never asked for control: nothing to take back.
    app._recover()
    assert session.leased is False

    session.lease_requested = True
    app.jog_direction = "forward"
    monkeypatch.setattr(tui_module.time, "monotonic", lambda: 10.0)
    app._recover()
    assert session.leased is True

    # An idle TUI (no held direction) never re-acquires.
    session.leased = False
    session.lease_requested = True
    app.jog_direction = None
    monkeypatch.setattr(tui_module.time, "monotonic", lambda: 20.0)
    app._recover()
    assert session.leased is False

    # A held direction retries, throttled, and reports why it failed.
    app.jog_direction = "forward"
    app.last_lease_retry = 20.5
    monkeypatch.setattr(tui_module.time, "monotonic", lambda: 21.0)
    app._recover()
    assert session.leased is False, "attempts must be throttled"

    session.acquire_error = UsageError("CONTROL_BUSY: another controller owns the robot")
    monkeypatch.setattr(tui_module.time, "monotonic", lambda: 30.0)
    app._recover()
    assert any("lease: CONTROL_BUSY" in line for line in app.log)


def test_main_loop_and_module_run(monkeypatch, fake_screen):
    app = TuiApp(Config(), FakeSession())
    screen = FakeScreen(keys=[curses.KEY_F1, ord("w"), ord("q")])
    app.run(screen)
    assert screen.nodelay_value is True and screen.keypad_value is True
    assert screen.erased >= 1 and screen.refreshed >= 1

    curses_failure = TuiApp(Config(), FakeSession())
    monkeypatch.setattr(curses, "curs_set", lambda value: (_ for _ in ()).throw(curses.error))
    curses_failure.run(FakeScreen(keys=[3]))
    assert curses_failure.running is False

    session = FakeSession()
    monkeypatch.setattr(tui_module, "Session", lambda config: session)
    monkeypatch.setattr(curses, "wrapper", lambda func: func(FakeScreen(keys=[3])))
    assert tui_module.run(Config()) == 0
    assert session.closed is True

    blocked = FakeSession(acquire_error=UsageError("lease busy"))
    monkeypatch.setattr(tui_module, "Session", lambda config: blocked)
    tui_module.run(Config())
    assert blocked.closed is True
