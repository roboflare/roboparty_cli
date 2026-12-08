import json
import urllib.error
from argparse import Namespace

import pytest

from roboparty_cli import commands
from roboparty_cli.config import Config
from roboparty_cli.errors import BoardSdkError, TransportError


class FakeResponse:
    def __init__(self, body=b'{"ok": true}'):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeSession:
    def __init__(self, config, verify_identity=True):
        self.config = config
        self.leased = False
        self.stop_latched = False
        self.calls = []
        self.closed = False

    def open(self, acquire=False):
        self.calls.append(("open", acquire))
        if acquire:
            self.acquire()
        return self

    def __enter__(self):
        return self.open()

    def __exit__(self, *args):
        self.close()
        return False

    def close(self):
        self.closed = True
        self.calls.append(("close",))

    def acquire(self):
        self.calls.append(("acquire",))
        self.leased = True
        return True

    def release(self):
        self.calls.append(("release",))
        self.leased = False
        return True

    def send_control(self, direction, speed=1.0, buttons=None):
        self.calls.append(("control", direction))

    def stop_jog(self):
        self.calls.append(("stop_jog",))

    def move(self, direction, duration, speed=1.0):
        self.calls.append(("move", direction, duration, speed))

    def press_button(self, name, hold=0.08):
        self.calls.append(("button", name, hold))

    def stop(self, clear=False):
        self.calls.append(("stop", clear))
        return {"type": "stop", "status": "ok"}

    def clear_stop(self):
        self.calls.append(("clear_stop",))
        return {"type": "stop", "status": "cleared"}

    def policy(self, name, action):
        self.calls.append(("policy", name, action))
        return {"type": "policy_response", "name": name}

    def reset(self):
        self.calls.append(("reset",))
        return {"type": "reset_response", "status": "ok"}

    def telemetry_snapshot(self):
        return {
            "battery": {"type": "battery", "timestamp": 1, "sequence": 1},
            "imu": {"type": "imu", "timestamp": 1, "sequence": 1},
        }


def parse(*tokens):
    return commands.parse_command(commands.build_parser(), list(tokens))


def dispatch(config, tokens, session=None, out=None):
    output = [] if out is None else out
    result = commands.dispatch_args(config, parse(*tokens), session=session, out=output.append)
    return result, output


def test_command_context_emit_formats(monkeypatch):
    captured = []
    plain = commands.CommandContext(Config(), out=captured.append)
    plain.emit({"a": 1}, "label")
    plain.emit("text")
    plain.emit({"a": 1})
    machine = commands.CommandContext(Config(json_output=True), out=captured.append)
    machine.emit({"a": 1})
    assert captured[0] == "label"
    assert captured[1] == "text"
    assert json.loads(captured[2]) == {"a": 1}
    assert json.loads(captured[3]) == {"a": 1}


def test_dispatch_args_reports_errors_to_stderr_by_default(monkeypatch, capsys):
    def failing(ctx, args):
        ctx.err("boom")
        return 1

    monkeypatch.setitem(commands.HANDLERS, "health", failing)
    assert commands.dispatch_args(Config(), parse("health")) == 1
    assert "boom" in capsys.readouterr().err


def test_http_commands_and_errors(monkeypatch):
    monkeypatch.setattr(commands.auth, "build_ssl_context", lambda config: None)
    monkeypatch.setattr(commands.auth, "verify_identity", lambda *args: None)
    config = Config(token="token")
    calls = []

    def urlopen(request, **kwargs):
        calls.append((request.full_url, request.headers.get("Authorization")))
        return FakeResponse()

    monkeypatch.setattr(commands.urllib.request, "urlopen", urlopen)
    for command in ("health", "identity", "status", "sysinfo"):
        result, output = dispatch(config, [command])
        assert result == 0 and "ok" in output[0]
    assert calls[0][1] == "Bearer token"
    assert "/api/status" in calls[2][0]

    dispatch(Config(), ["health"])

    def http_error(*args, **kwargs):
        raise urllib.error.HTTPError("url", 500, "nope", {}, None)

    monkeypatch.setattr(commands.urllib.request, "urlopen", http_error)
    with pytest.raises(TransportError, match="HTTP 500"):
        dispatch(config, ["health"])

    def url_error(*args, **kwargs):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(commands.urllib.request, "urlopen", url_error)
    with pytest.raises(TransportError, match="GET /health failed"):
        dispatch(config, ["health"])


def test_telemetry_streams_only_wanted_new_messages(monkeypatch):
    monkeypatch.setattr(commands, "Session", FakeSession)
    clocks = iter([0.0, 0.0, 0.01, 0.02])
    monkeypatch.setattr(commands.time, "monotonic", lambda: next(clocks, 1.0))
    monkeypatch.setattr(commands.time, "sleep", lambda seconds: None)
    result, output = dispatch(Config(), ["telemetry", "--types", "battery", "--duration", "0.01"])
    assert result == 0
    assert all(json.loads(line)["type"] == "battery" for line in output)
    assert len(output) == 1


def test_telemetry_prints_frames_without_timestamp_or_sequence(monkeypatch):
    class TickingSession(FakeSession):
        def __init__(self, config, verify_identity=True):
            super().__init__(config, verify_identity)
            self.count = 0

        def telemetry_snapshot(self):
            self.count += 1
            return {"battery": {"type": "battery", "voltage": 11.0 + self.count}}

    monkeypatch.setattr(commands, "Session", TickingSession)
    clocks = iter([0.0, 0.0, 0.005, 0.01])
    monkeypatch.setattr(commands.time, "monotonic", lambda: next(clocks, 1.0))
    monkeypatch.setattr(commands.time, "sleep", lambda seconds: None)
    result, output = dispatch(Config(), ["telemetry", "--types", "battery", "--duration", "0.01"])
    assert result == 0
    assert len(output) == 3 and len(set(output)) == 3


def test_telemetry_warns_when_the_lease_is_held_elsewhere(monkeypatch):
    from roboparty_cli.errors import LeaseError

    class BusySession(FakeSession):
        def acquire(self):
            self.calls.append(("acquire_blocked",))
            raise LeaseError("CONTROL_BUSY: another controller owns the robot")

    monkeypatch.setattr(commands, "Session", BusySession)
    clocks = iter([0.0, 0.0, 0.01])
    monkeypatch.setattr(commands.time, "monotonic", lambda: next(clocks, 1.0))
    monkeypatch.setattr(commands.time, "sleep", lambda seconds: None)

    errors = []
    ctx = commands.CommandContext(Config(), out=lambda message: None, err=errors.append)
    assert commands.cmd_telemetry(ctx, parse("telemetry", "--duration", "0.01")) == 0
    assert any("CONTROL_BUSY" in line for line in errors)


def test_telemetry_reuses_the_shared_session(monkeypatch):
    created = []

    class RecordingSession(FakeSession):
        def __init__(self, config, verify_identity=True):
            super().__init__(config, verify_identity)
            created.append(self)

    monkeypatch.setattr(commands, "Session", RecordingSession)
    clocks = iter([0.0, 0.0, 0.01, 0.02])
    monkeypatch.setattr(commands.time, "monotonic", lambda: next(clocks, 1.0))
    monkeypatch.setattr(commands.time, "sleep", lambda seconds: None)

    shared = RecordingSession(Config())
    created.clear()
    result, output = dispatch(Config(), ["telemetry", "--duration", "0.01"], session=shared)
    assert result == 0 and output
    assert created == [], "a shared session must not spawn a second WebSocket"
    assert ("acquire",) in shared.calls
    assert shared.closed is False

    clocks = iter([0.0, 0.0, 0.01])
    result, output = dispatch(Config(), ["telemetry", "--duration", "0.01"])
    assert result == 0 and output
    assert created and created[0].closed is True


def test_lease_commands_with_one_shot_and_shared_sessions(monkeypatch):
    monkeypatch.setattr(commands, "Session", FakeSession)
    result, output = dispatch(Config(), ["lease", "status"])
    assert result == 0 and "unknown" in output[0]

    shared = FakeSession(Config())
    result, output = dispatch(Config(), ["lease", "status"], session=shared)
    assert "released" in output[0]

    result, output = dispatch(Config(), ["lease", "acquire"])
    assert result == 0 and "acquired" in output[0]

    result, output = dispatch(Config(), ["lease", "release"], session=shared)
    assert result == 0 and "released" in output[0]


def test_movement_button_and_safety_commands(monkeypatch):
    monkeypatch.setattr(commands, "Session", FakeSession)
    monkeypatch.setattr(commands.time, "sleep", lambda seconds: None)

    created = []

    class CapturingSession(FakeSession):
        def __init__(self, config, verify_identity=True):
            super().__init__(config, verify_identity)
            created.append(self)

    monkeypatch.setattr(commands, "Session", CapturingSession)
    result, output = dispatch(Config(), ["move", "stop"])
    assert result == 0 and "stopped" in output[0]
    assert ("acquire",) not in created[0].calls
    assert ("control", "stop") in created[0].calls

    monkeypatch.setattr(commands, "Session", FakeSession)
    shared = FakeSession(Config())
    dispatch(Config(), ["move", "stop"], session=shared)
    assert ("stop_jog",) in shared.calls
    assert ("control", "stop") in shared.calls
    assert ("acquire",) not in shared.calls

    for tokens, expected in (
        (["move", "forward", "--duration", "0.1"], "moved"),
        (["button", "x", "--hold", "0.01"], "pressed"),
        (["enable"], "enabled"),
        (["policy", "start", "--name", "follow"], "policy_response"),
        (["estop"], "ok"),
        (["estop-clear"], "cleared"),
        (["reset"], "ok"),
    ):
        result, output = dispatch(Config(), tokens)
        assert result == 0
        assert expected in output[0]

    interactive = FakeSession(Config())
    dispatch(Config(), ["estop-clear"], session=interactive)
    assert ("acquire",) in interactive.calls

    owned = FakeSession(Config())
    owned.leased = False
    commands.cmd_button(commands.CommandContext(Config(), out=lambda message: None), parse("button", "a"))
    commands.cmd_enable(commands.CommandContext(Config(), session=owned, out=lambda message: None), parse("enable"))
    assert owned.leased is True


def test_policy_start_and_reset_acquire_the_lease_but_policy_stop_does_not(monkeypatch):
    """ControlLease.dispatch only runs commands for the lease holder."""
    started = FakeSession(Config(transport="proto"))
    dispatch(Config(transport="proto"), ["policy", "start", "--name", "walk"],
             session=started)
    kinds = [call[0] for call in started.calls]
    assert kinds.index("acquire") < kinds.index("policy")
    assert ("policy", "walk", "start") in started.calls

    stopped = FakeSession(Config(transport="proto"))
    dispatch(Config(transport="proto"), ["policy", "stop", "--name", "walk"],
             session=stopped)
    assert ("acquire",) not in stopped.calls
    assert ("policy", "walk", "stop") in stopped.calls

    reset = FakeSession(Config(transport="proto"))
    dispatch(Config(transport="proto"), ["reset"], session=reset)
    kinds = [call[0] for call in reset.calls]
    assert kinds.index("acquire") < kinds.index("reset")


def test_board_command_error_paths(monkeypatch, tmp_path):
    with pytest.raises(BoardSdkError, match="unknown board command"):
        commands.cmd_board(commands.CommandContext(Config()), Namespace(board_command="bogus"))

    with pytest.raises(BoardSdkError, match="not found"):
        dispatch(Config(sample_dir=str(tmp_path)), ["board", "imu"])

    (tmp_path / "imu_py_example.py").write_text("# stub\n", encoding="utf-8")
    recorded = []

    def fake_run(command, check):
        recorded.append(command)
        return Namespace(returncode=0)

    monkeypatch.setattr(commands.subprocess, "run", fake_run)
    result, output = dispatch(Config(sample_dir=str(tmp_path)), ["board", "imu", "details"])
    assert result == 0 and recorded[0][-1] == "details"
    assert "running" in output[0]

    (tmp_path / "motion_player.py").write_text("# stub\n", encoding="utf-8")
    dispatch(Config(sample_dir=str(tmp_path)), [
        "board", "motion", "--motion_file", "walk.npz",
        "--config_file", "robot.yaml", "--usd2urdf",
    ])
    assert "--usd2urdf" in recorded[-1]

    def failed(command, check):
        return Namespace(returncode=3)

    monkeypatch.setattr(commands.subprocess, "run", failed)
    with pytest.raises(BoardSdkError, match="exited with code 3"):
        dispatch(Config(sample_dir=str(tmp_path)), ["board", "imu"])


@pytest.mark.parametrize("tokens,expected", [
    (["board", "imu"], []),
    (["board", "imu", "--rate", "50"], ["--rate", "50"]),
    (["board", "imu", "details", "--rate", "50"], ["details", "--rate", "50"]),
    (["board", "imu", "--", "--rate", "50"], ["--rate", "50"]),
    (["board", "set-zero", "--", "--debug"], ["--debug"]),
])
def test_board_passthrough_arguments_are_split_before_parsing(tokens, expected):
    args = commands.parse_command(commands.build_parser(), tokens)
    assert args.board_command == tokens[1]
    assert args.extra == expected


def test_parse_command_still_rejects_unknown_flags_of_other_commands():
    with pytest.raises(SystemExit):
        commands.parse_command(commands.build_parser(), ["health", "--rate", "50"])


def test_dispatch_text_and_unsupported_commands(monkeypatch):
    with pytest.raises(ValueError, match="unsupported command"):
        commands.dispatch_args(Config(), Namespace(command="bogus"))

    logged = []
    session = FakeSession(Config())
    session.output = logged.append
    assert commands.dispatch_text(session, "") == 0
    assert commands.dispatch_text(session, "help") == 0
    assert commands.dispatch_text(session, "clear") == 0
    assert commands.dispatch_text(session, "quit") == 0
    assert any("commands:" in line and "pair" in line for line in logged)
    assert commands.dispatch_text(session, "lease status") == 0
    assert ("acquire",) not in session.calls

    with pytest.raises(ValueError, match="invalid command"):
        commands.dispatch_text(session, 'unclosed "quote')

    class NoCommandParser:
        def parse_args(self, tokens):
            return Namespace(command=None)

    monkeypatch.setattr(commands, "build_parser", lambda parser_class=None: NoCommandParser())
    with pytest.raises(ValueError, match="unknown command"):
        commands.dispatch_text(session, "gibberish")


def test_dispatch_text_reports_usage_errors_without_exiting():
    logged = []
    session = FakeSession(Config())
    session.output = logged.append

    with pytest.raises(commands.UsageError, match="required"):
        commands.dispatch_text(session, "move")
    with pytest.raises(commands.UsageError):
        commands.dispatch_text(session, "health --bogus")
    with pytest.raises(commands.UsageError, match="interactive mode"):
        commands.dispatch_text(session, "--help")
    assert session.calls == []


class FakePayload:
    tls_spki_sha256 = "sha256:AA:BB"


def test_pair_forget_and_argument_checks(tmp_path):
    config = Config(pair_file=str(tmp_path / "paired.json"))
    result, output = dispatch(config, ["pair", "--forget"])
    assert result == 0 and "no stored pairing" in output[0]

    pairing_entry = {"appKeyId": "abc", "privateKeyPem": "pem"}
    commands.pairing.save_credentials(config, pairing_entry)
    result, output = dispatch(config, ["pair", "--forget"])
    assert result == 0 and "forgot pairing" in output[0]
    assert commands.pairing.load_entry(config) is None

    result, output = dispatch(Config(json_output=True, pair_file=str(tmp_path / "p.json")),
                              ["pair", "--forget"])
    assert json.loads(output[0])["removed"] is False

    with pytest.raises(commands.UsageError, match="cannot be combined"):
        dispatch(Config(), ["pair", "--forget", "--uri", "roboparty://pair?data=x"])
    with pytest.raises(commands.UsageError, match="needs --uri"):
        dispatch(Config(), ["pair"])


def pair_stubs(monkeypatch, replaced=(), token="jwt-secret", expires_at=1234.0):
    calls = {}

    def register(config, payload, public_key, device_name):
        calls["register"] = {"config": config, "public_key": public_key,
                             "device_name": device_name}
        return "appkey0000000001", list(replaced)

    def login(config, entry):
        calls["login"] = {"config": config, "entry": entry}
        return token, expires_at

    monkeypatch.setattr(commands.pairing, "parse_pairing_uri", lambda uri: FakePayload())
    monkeypatch.setattr(commands.auth, "fetch_identity", lambda config: {"devicePublicKey": "x"})
    monkeypatch.setattr(commands.pairing, "verify_pairing_payload",
                        lambda payload, identity: calls.setdefault("verified", identity))
    monkeypatch.setattr(commands.pairing, "register_app", register)
    monkeypatch.setattr(commands.app_auth, "challenge_login", login)
    return calls


def test_pair_registers_logs_in_and_stores_credentials(monkeypatch, tmp_path):
    pair_file = tmp_path / "paired.json"
    calls = pair_stubs(monkeypatch, replaced=["oldkey"])
    config = Config(pair_file=str(pair_file))
    result, output = dispatch(config, ["pair", "--uri", "roboparty://pair?data=x"])

    assert result == 0
    assert output[0] == "paired with 127.0.0.1:9000 as appkey0000000001; robot replaced oldkey"
    assert "jwt-secret" not in output[0]
    assert calls["verified"] == {"devicePublicKey": "x"}
    assert calls["register"]["config"].tls_pin == "aabb"
    assert calls["register"]["device_name"] == "roboparty-cli"
    entry = calls["login"]["entry"]
    assert entry["appKeyId"] == "appkey0000000001"
    assert entry["privateKeyPem"].startswith("-----BEGIN PRIVATE KEY-----")
    assert entry["tlsPin"] == "aabb"

    stored = json.loads(pair_file.read_text(encoding="utf-8"))
    assert stored["robots"]["127.0.0.1:9000"]["deviceName"] == "roboparty-cli"


def test_pair_json_output_and_force(monkeypatch, tmp_path):
    pair_file = tmp_path / "paired.json"
    pair_stubs(monkeypatch)
    config = Config(json_output=True, pair_file=str(pair_file))
    result, output = dispatch(config, ["pair", "--uri", "roboparty://pair?data=x",
                                       "--device-name", "workstation"])
    assert result == 0
    document = json.loads(output[0])
    assert document["paired"] is True
    assert document["appKeyId"] == "appkey0000000001"
    assert document["replaced"] == []
    assert document["expiresAt"] == 1234.0
    assert "jwt-secret" not in output[0]

    with pytest.raises(commands.UsageError, match="already paired"):
        dispatch(config, ["pair", "--uri", "roboparty://pair?data=x"])

    pair_stubs(monkeypatch)
    result, _ = dispatch(config, ["pair", "--uri", "roboparty://pair?data=x", "--force"])
    assert result == 0


def test_pair_forget_clears_a_corrupt_store(tmp_path):
    """A damaged credential file must be removable without hand-editing it."""
    pair_file = tmp_path / "paired.json"
    pair_file.write_text("{not json", encoding="utf-8")
    result, output = dispatch(Config(pair_file=str(pair_file)), ["pair", "--forget"])
    assert result == 0
    assert output[0] == "forgot pairing for 127.0.0.1:9000"
    assert not pair_file.exists()


def test_pair_is_available_from_the_interactive_command_line(tmp_path):
    config = Config(pair_file=str(tmp_path / "paired.json"))
    commands.pairing.save_credentials(config, {"appKeyId": "appkey0000000001"})
    logged = []
    session = FakeSession(config)
    session.output = logged.append

    assert commands.dispatch_text(session, "pair --forget") == 0
    assert any("forgot pairing" in line for line in logged)
    assert commands.pairing.load_entry(config) is None

    with pytest.raises(commands.UsageError, match="needs --uri"):
        commands.dispatch_text(session, "pair")
