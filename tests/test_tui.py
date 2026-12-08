import curses

from roboparty_cli.config import Config
from roboparty_cli.tui import LineEditor, TuiApp, complete_input, jog_direction_for_key


class FakeSession:
    def __init__(self):
        self.config = Config()
        self.leased = False
        self.stop_latched = False
        self.last_error = None
        self.telemetry = {}
        self.calls = []
        self.output = print

    def start_jog(self, direction):
        self.calls.append(("jog", direction))

    def stop_jog(self):
        self.calls.append(("stop",))

    def dispatch(self, text, out=None):
        self.calls.append(("dispatch", text))
        return 0


def test_completion_helpers():
    assert complete_input("mov")[0] == "move "
    assert complete_input("move for")[0] == "move forward "
    assert "forward" in complete_input("move for")[1]
    assert jog_direction_for_key("w") == "forward"
    assert jog_direction_for_key(curses.KEY_LEFT) == "left"


def test_line_editor_history_and_submit():
    editor = LineEditor()
    assert editor.handle_key("h") is None
    assert editor.handle_key("i") is None
    assert editor.handle_key("\n") == "hi"
    assert editor.text == ""
    assert editor.handle_key(curses.KEY_UP) is None
    assert editor.text == "hi"


def test_tui_mode_toggle_jog_and_estop():
    session = FakeSession()
    app = TuiApp(session.config, session)
    app.handle_key(curses.KEY_F1)
    assert app.mode == "jog"
    app.handle_key("w")
    assert ("jog", "forward") in session.calls
    app.handle_key("e")
    assert ("dispatch", "estop") in session.calls
    app.handle_key("E")
    assert ("dispatch", "estop-clear") in session.calls
    app.last_key_time = 0
    app.handle_key(-1)
    assert session.calls[-1] == ("stop",)
    app.handle_key(curses.KEY_F1)
    assert app.mode == "cmd"


def test_tui_command_and_exit():
    session = FakeSession()
    app = TuiApp(session.config, session)
    for key in "lease status":
        app.handle_key(key)
    app.handle_key("\n")
    assert ("dispatch", "lease status") in session.calls
    for key in "exit":
        app.handle_key(key)
    app.handle_key("\n")
    assert app.running is False
