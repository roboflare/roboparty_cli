import threading
import time

import pytest

from roboparty_cli import session as session_module
from roboparty_cli.config import Config
from roboparty_cli.errors import LeaseError, ProtoDependencyError, StoppedError, TransportError


class FakeTransport:
    def __init__(self, config, verify_identity=True):
        self.config = config
        self.sent = []
        self.closed = False
        self.recv_outcomes = iter([TransportError("receiver closed")])
        self.on_send = None
        self.send_error = None

    def connect(self):
        return self

    def next_sequence(self):
        return len(self.sent) + 1

    def _record(self, message):
        self.sent.append(message)
        if self.send_error:
            raise self.send_error
        if self.on_send:
            self.on_send(message, self)

    def send_json(self, message):
        self._record(message)

    def send_bytes(self, message):
        self._record({"binary": message})

    def recv(self, timeout=None):
        outcome = next(self.recv_outcomes, None)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is None:
            # Exhausted: behave like a silent link instead of killing the loop.
            time.sleep(0.005)
            raise TimeoutError()
        return outcome

    def close(self):
        self.closed = True


def wait_for(predicate, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition was not met in time")


def make_session(monkeypatch, config=None):
    monkeypatch.setattr(session_module, "Transport", FakeTransport)
    monkeypatch.setattr(session_module, "HEARTBEAT_INTERVAL", 0.01)
    monkeypatch.setattr(session_module, "INPUT_INTERVAL", 0.001)
    return session_module.Session(config or Config())


def quiet_session(monkeypatch, config=None):
    """A session whose receive loop keeps timing out instead of dying."""
    session = make_session(monkeypatch, config)
    session.transport.recv_outcomes = iter([])
    return session


def lease_responder(session, status="acquired", code=None):
    def on_send(message, transport):
        if message.get("type") == "lease.acquire":
            response = {"type": "lease", "status": status}
            if code:
                response["code"] = code
            session.messages.put(response)
        elif message.get("type") == "lease.release":
            session.messages.put({"type": "lease", "status": "released"})
    return on_send


def action_responder(session, status="ok", reason="", proto_response=None):
    def on_send(message, transport):
        lease_responder(session)(message, transport)
        if message.get("type") == "stop":
            session.messages.put({"type": "stop", "request_id": "fixed",
                                  "status": status, "reason": reason})
        elif "binary" in message:
            response = proto_response or "stop_ack"
            payload = {"type": response, "request_id": "fixed", "status": status, "reason": reason}
            if response == "policy_response":
                payload = {"type": "policy_response", "name": "follow", "state": "RUNNING"}
            elif response == "reset_response":
                payload = {"type": "reset_response", "status": "ok"}
            session.messages.put(payload)
    return on_send


def test_open_close_and_context_manager(monkeypatch):
    session = make_session(monkeypatch)
    session._closed = True
    with pytest.raises(TransportError, match="session is closed"):
        session.open()

    with make_session(monkeypatch) as opened:
        assert opened.transport.closed is False
    assert opened.transport.closed is True
    opened.close()


def test_close_releases_lease_and_swallows_errors(monkeypatch):
    session = make_session(monkeypatch)
    session.transport.on_send = lease_responder(session)
    session.open(acquire=True)
    assert session.leased is True
    session.close()
    assert session.transport.closed is True

    broken = make_session(monkeypatch)
    broken.leased = True
    broken.transport.send_error = OSError("cannot send")
    broken.close()


def test_close_warning_keeps_json_stdout_clean(monkeypatch, capsys):
    warned = []
    session = make_session(monkeypatch, Config(json_output=True))
    session.output = warned.append
    session.leased = True
    session.transport.send_error = OSError("cannot send")
    session.close()
    assert warned == []
    assert "could not send a neutral frame" in capsys.readouterr().err

    plain = make_session(monkeypatch)
    plain.output = warned.append
    plain.leased = True
    plain.transport.send_error = OSError("cannot send")
    plain.close()
    assert any("could not send a neutral frame" in line for line in warned)

    release_failure = make_session(monkeypatch, Config(json_output=True))
    release_failure.output = warned.append
    release_failure.leased = True

    def failing_release(wait=True):
        raise TransportError("no release")

    monkeypatch.setattr(release_failure, "release", failing_release)
    release_failure.close()
    assert "could not release the lease" in capsys.readouterr().err


def test_close_releases_the_lease_even_when_the_neutral_frame_fails(monkeypatch):
    session = make_session(monkeypatch)
    session.transport.on_send = lease_responder(session)
    session.open(acquire=True)
    assert session.leased is True

    def no_neutral_frame(*args, **kwargs):
        raise TransportError("cannot encode a neutral frame")

    monkeypatch.setattr(session, "send_control", no_neutral_frame)
    session.close()
    assert session.leased is False
    assert {"type": "lease.release"} in session.transport.sent


def test_receive_loop_handles_timeouts_telemetry_and_errors(monkeypatch):
    session = make_session(monkeypatch)
    session.transport.recv_outcomes = iter([
        TimeoutError(),
        None,
        {"type": "battery", "timestamp": 1},
        {"type": "error", "code": "BOOM", "message": "bad"},
        TransportError("receiver closed"),
    ])
    session.open()
    wait_for(lambda: session.last_error == "receiver closed")
    assert session.telemetry_snapshot()["battery"]["timestamp"] == 1
    assert any(message.get("type") == "error" for message in session.messages.queue)
    wait_for(lambda: not session._receive_thread.is_alive())
    session.close()


def test_receive_loop_stops_when_session_is_closed(monkeypatch):
    session = make_session(monkeypatch)
    session.transport.recv = lambda timeout=None: time.sleep(0.01)
    session.open()
    session._closed = True
    session._receive_thread.join(timeout=0.5)
    assert not session._receive_thread.is_alive()


def test_jog_thread_reuse_and_idle_loop(monkeypatch):
    session = make_session(monkeypatch)
    session.open()
    session.start_jog("forward")
    thread = session._jog_thread
    session.start_jog("forward")
    assert session._jog_thread is thread
    session.stop_jog()
    thread.join(timeout=0.5)

    idle = make_session(monkeypatch)
    idle.open()
    idle._jog_stop.wait = lambda timeout: idle._jog_stop.set()
    worker = threading.Thread(target=idle._jog_loop)
    worker.start()
    worker.join(timeout=0.5)
    assert not worker.is_alive()
    idle.close()


def test_recv_until_deadline_requeues_skipped_messages(monkeypatch):
    session = quiet_session(monkeypatch)
    session.open()
    skipped = {"type": "heartbeat"}
    session.messages.put(skipped)
    clocks = iter([0.0, 0.0, 2.0])
    with monkeypatch.context() as patch:
        patch.setattr(session_module.time, "monotonic", lambda: next(clocks, 2.0))
        with pytest.raises(TimeoutError):
            session.recv_until(lambda message: False, timeout=1.0)
    assert session.messages.get_nowait() == skipped
    session.close()


def test_recv_and_recv_until_handle_timeouts_and_errors(monkeypatch):
    session = quiet_session(monkeypatch, Config(timeout=0.01))
    session.open()
    with pytest.raises(TimeoutError):
        session.recv()
    with pytest.raises(TimeoutError):
        session.recv_until(lambda message: True, timeout=0.01)

    unmatched = {"type": "heartbeat"}
    session.messages.put(unmatched)
    with pytest.raises(TimeoutError):
        session.recv_until(lambda message: False, timeout=0.01)
    assert session.messages.get_nowait() == unmatched

    failing = {"type": "error", "code": "CONTROL_BUSY", "message": "busy"}
    session.messages.put(failing)
    with pytest.raises(LeaseError):
        session.recv_until(lambda message: True, timeout=0.01)
    assert session.messages.get_nowait() == failing

    wanted = {"type": "stop", "status": "ok"}
    session.messages.put(wanted)
    assert session.recv_until(lambda message: message["type"] == "stop", timeout=0.01) == wanted
    assert session.telemetry_snapshot() == {}
    session.close()


def json_lease_responder(session, statuses=None, frame_type="lease"):
    """Answer the JSON lease frames the CLI sends, on /ws-json and on /ws alike."""
    statuses = statuses or {}
    default = {"lease.acquire": "acquired", "lease.release": "released",
               "heartbeat": "heartbeat"}
    seen = []

    def on_send(message, transport):
        kind = message.get("type")
        if kind not in default:
            return
        seen.append(kind)
        session.messages.put({
            "type": frame_type,
            "status": statuses.get(kind, default[kind]),
        })

    on_send.seen = seen
    return on_send


def test_proto_lease_uses_json_text_frames(monkeypatch):
    """A binary lease_command is rejected by the server, so proto still sends JSON."""
    proto = make_session(monkeypatch, Config(transport="proto"))
    responder = json_lease_responder(proto)
    proto.transport.on_send = responder
    proto.open()

    assert proto.acquire() is True
    assert responder.seen[0] == "lease.acquire"
    assert proto.transport.sent[0] == {"type": "lease.acquire"}
    assert all("binary" not in message for message in proto.transport.sent)

    wait_for(lambda: "heartbeat" in responder.seen)

    assert proto.release(wait=True) is True
    assert "lease.release" in responder.seen
    assert proto.leased is False
    proto.close()


def test_proto_lease_accepts_status_enum_names(monkeypatch):
    assert session_module.Session._is_lease({"type": "lease"}) is True
    assert session_module.Session._is_lease({"type": "lease_response"}) is True
    assert session_module.Session._is_lease({"type": "heartbeat"}) is False

    # responses.proto spells the enum STATUS_ACQUIRED; decoding must survive it.
    prefixed = make_session(monkeypatch, Config(transport="proto"))
    prefixed.transport.on_send = json_lease_responder(
        prefixed, {"lease.acquire": "STATUS_ACQUIRED"}, frame_type="lease_response")
    prefixed.open()
    assert prefixed.acquire() is True
    prefixed.close()

    busy = make_session(monkeypatch, Config(transport="proto"))
    busy.transport.on_send = json_lease_responder(
        busy, {"lease.acquire": "STATUS_BUSY"}, frame_type="lease_response")
    busy.open()
    with pytest.raises(LeaseError):
        busy.acquire()
    assert busy.leased is False
    busy.close()

    stopped = make_session(monkeypatch, Config(transport="proto"))
    stopped.transport.on_send = json_lease_responder(
        stopped, {"lease.acquire": "STATUS_STOPPED"}, frame_type="lease_response")
    stopped.open()
    with pytest.raises(StoppedError):
        stopped.acquire()
    stopped.close()


def test_lease_acquire_release_and_heartbeat_failure(monkeypatch):
    session = make_session(monkeypatch)
    session.transport.on_send = lease_responder(session)
    session.open(acquire=True)
    assert session.leased is True
    assert session.acquire() is True

    heartbeat_thread = session._heartbeat_thread
    assert heartbeat_thread is not None
    session.release(wait=True)
    assert session.leased is False
    # The heartbeat thread only stops after waking up, so let it finish before
    # the assertions keep probing the session.
    wait_for(lambda: not heartbeat_thread.is_alive())
    assert session.release() is True

    session.acquire()
    session.transport.on_send = None

    def no_response(*args, **kwargs):
        raise TransportError("no response")

    with monkeypatch.context() as patch:
        patch.setattr(session, "recv_until", no_response)
        session.release(wait=True)
    assert session.leased is False

    session.transport.on_send = lease_responder(session)
    session.acquire()
    session.close()


def test_heartbeat_failure_is_recorded(monkeypatch):
    session = make_session(monkeypatch)
    session.transport.on_send = lease_responder(session)
    session.open(acquire=True)
    session.transport.send_error = OSError("heartbeat failed")
    wait_for(lambda: session.last_error and "heartbeat failed" in session.last_error)
    session.close()


def test_lease_rejects_stopped_and_unexpected_status(monkeypatch):
    session = make_session(monkeypatch)
    session.transport.on_send = lease_responder(session, status="acquired", code="CONTROL_STOPPED")
    with pytest.raises(StoppedError):
        session.acquire()
    assert session.stop_latched is True

    # The JSON gateway only sets the status: the latch must still be recorded
    # so the status bar and `lease status` agree with the error.
    bare = make_session(monkeypatch)
    bare.transport.on_send = lease_responder(bare, status="stopped")
    with pytest.raises(StoppedError, match="roboparty estop-clear"):
        bare.acquire()
    assert bare.stop_latched is True
    assert bare.leased is False

    other = make_session(monkeypatch)
    other.transport.on_send = lease_responder(other, status="weird")
    with pytest.raises(TransportError, match="unexpected lease response"):
        other.acquire()


def test_receive_loop_marks_a_revoked_lease_unleased(monkeypatch):
    """rp_server pushes lease/expired; the client must stop thinking it owns control."""
    session = make_session(monkeypatch)
    session.leased = True
    session.transport.recv_outcomes = iter([
        {"type": "lease", "status": "expired", "ttl_ms": 3000, "input_timeout_ms": 500},
        {"type": "battery", "timestamp": 2},
        TransportError("receiver closed"),
    ])
    session.open()
    wait_for(lambda: not session.leased)
    assert session.telemetry_snapshot()["battery"]["timestamp"] == 2
    wait_for(lambda: session.last_error == "receiver closed")
    session.close()


def test_waiting_callers_get_the_receive_failure_instead_of_a_timeout(monkeypatch):
    """A dead receive thread (e.g. missing proto bindings) must surface its error."""
    session = make_session(monkeypatch)
    session.open()
    wait_for(lambda: session.disconnected)
    with pytest.raises(TransportError, match="receiver closed"):
        session.recv(timeout=0.01)
    with pytest.raises(TransportError, match="receiver closed"):
        session.recv_until(lambda message: True, timeout=0.01)
    session.close()


def test_receive_failure_keeps_the_proto_exit_code(monkeypatch):
    """The receive thread runs user code, so its ProtoDependencyError keeps exit 7."""
    session = make_session(monkeypatch, Config(transport="proto"))
    session.transport.recv_outcomes = iter([ProtoDependencyError("needs the bindings")])
    session.open()
    wait_for(lambda: session.disconnected)
    with pytest.raises(ProtoDependencyError) as failure:
        session.acquire(timeout=0.05)
    assert failure.value.exit_code == 7
    session.close()


def test_acquire_discards_frames_about_a_lease_it_already_lost(monkeypatch):
    """A queued expiration or LEASE_REQUIRED cannot answer the next acquire (N3)."""
    session = quiet_session(monkeypatch)
    responder = json_lease_responder(session)
    session.transport.on_send = responder
    session.open()
    assert session.acquire() is True

    session.leased = False
    session.messages.put({"type": "lease", "status": "expired", "input_timeout_ms": 500})
    session.messages.put({"type": "error", "code": "LEASE_REQUIRED", "message": "no"})
    session.messages.put({"type": "lease", "status": "released"})
    session.messages.put({"type": "lease", "status": "heartbeat"})
    session.messages.put({"type": "battery", "timestamp": 3})

    assert session.acquire() is True
    assert responder.seen.count("lease.acquire") == 2
    session.close()


def test_acquire_ignores_a_heartbeat_reply_queued_before_it(monkeypatch):
    session = quiet_session(monkeypatch)

    def on_send(message, transport):
        if message.get("type") == "lease.acquire":
            # A release notice and the 1s heartbeat reply can be ahead of the
            # acquire answer; neither proves that we own control again.
            session.messages.put({"type": "lease", "status": "released"})
            session.messages.put({"type": "lease", "status": "heartbeat"})
            session.messages.put({"type": "lease", "status": "acquired"})

    session.transport.on_send = on_send
    session.open()
    assert session.acquire() is True
    assert session.leased is True
    session.close()


def test_acquire_reports_a_revoked_lease_instead_of_a_transport_error(monkeypatch):
    """An expired notice is a lease failure (exit 4), not an unexpected response."""
    session = quiet_session(monkeypatch)

    def on_send(message, transport):
        if message.get("type") == "lease.acquire":
            session.messages.put({
                "type": "lease", "status": "expired", "ttl_ms": 3000, "input_timeout_ms": 250})

    session.transport.on_send = on_send
    session.open()
    with pytest.raises(LeaseError, match="after 250ms") as failure:
        session.acquire(timeout=0.05)
    assert failure.value.exit_code == 4
    assert session.leased is False
    session.close()


def test_acquire_survives_a_release_notice_that_arrives_after_the_request(monkeypatch):
    """A revoked frame that is not an expiration cannot fail the acquire."""
    session = quiet_session(monkeypatch)

    def on_send(message, transport):
        if message.get("type") == "lease.acquire":
            session.messages.put({"type": "lease", "status": "released"})
            session.messages.put({"type": "lease", "status": "acquired"})

    session.transport.on_send = on_send
    session.open()
    assert session.acquire() is True
    assert session.leased is True
    session.close()


def test_lease_timeout_message_names_the_server_input_timeout():
    with pytest.raises(TimeoutError):
        session_module.Session._raise_lease_timeout(None)
    with pytest.raises(LeaseError, match="after 250ms"):
        session_module.Session._raise_lease_timeout({"input_timeout_ms": 250})
    with pytest.raises(LeaseError, match="after 500ms"):
        session_module.Session._raise_lease_timeout({})


def test_jog_loop_takes_the_lease_back_before_it_moves(monkeypatch):
    """Holding a key after the server revoked control must move again (N1)."""
    session = make_session(monkeypatch)
    session.transport.on_send = json_lease_responder(session)
    session.open()
    session.start_jog("forward")
    wait_for(lambda: session.leased)
    controls = [message for message in session.transport.sent if message.get("type") == "control"]
    assert controls

    # The lease is gone but the key is still held: the loop re-acquires first.
    session.leased = False
    session.transport.on_send = None
    session.transport.send_error = TransportError("lease gone")
    wait_for(lambda: session.last_error and "control failed" in session.last_error)
    session.stop_jog()
    session.close()


def test_control_button_and_proto_paths(monkeypatch, proto_bindings):
    session = make_session(monkeypatch)
    session.open()
    session.send_control("forward", 0.5, buttons={"x": True})
    session.press_button("a", hold=0)
    assert session.transport.sent[0]["right_stick_y"] == -0.5
    assert session.transport.sent[1]["btn_a"] is True
    assert session.transport.sent[2]["btn_a"] is False
    with pytest.raises(ValueError):
        session.press_button("nope")
    with pytest.raises(ProtoDependencyError, match="only available with --transport proto"):
        session.press_button("ls")
    with pytest.raises(ProtoDependencyError, match="only available with --transport proto"):
        session.press_button("mode")

    proto = make_session(monkeypatch, Config(transport="proto"))
    proto.open()
    proto.send_control("back")
    proto.press_button("b", hold=0)
    proto.press_button("ls", hold=0)
    assert all("binary" in message for message in proto.transport.sent)
    session.close()
    proto.close()


def test_jog_and_move_paths(monkeypatch):
    session = make_session(monkeypatch)
    session.transport.on_send = lease_responder(session)
    session.open()
    with pytest.raises(ValueError):
        session.move("forward", 0)
    with pytest.raises(ValueError):
        session.start_jog("diagonal")

    session.move("forward", 0.01, speed=0.5)
    wait_for(lambda: session._jog_thread is not None and not session._jog_thread.is_alive(),
             timeout=2.0)
    controls = [message for message in session.transport.sent if message.get("type") == "control"]
    assert controls and controls[-1]["right_stick_y"] == 0.0

    session.transport.send_error = OSError("send failed")
    session.start_jog("left")
    wait_for(lambda: session.last_error and "control failed" in session.last_error)
    session.stop_jog()

    session.transport.send_error = None
    session.move("back", 0.001)
    with monkeypatch.context() as patch:
        patch.setattr(session, "start_jog", lambda direction, speed=1.0: None)
        session.move("forward", 0.001)
    session.close()


def test_reconnect_discards_a_paired_jwt_and_reacquires_the_lease(monkeypatch):
    """A 900s app-key JWT must never be replayed after a reconnect."""
    config = Config()
    config.token = "paired-jwt"
    config.paired_login = True
    session_ref = {}
    created = []

    class ResponderTransport(FakeTransport):
        def __init__(self, config, verify_identity=True):
            super().__init__(config, verify_identity)
            self.on_send = lambda message, transport: json_lease_responder(
                session_ref["session"])(message, transport)
            created.append(self)

    monkeypatch.setattr(session_module, "Transport", ResponderTransport)
    session = session_module.Session(config)
    session_ref["session"] = session
    session.open(acquire=True)
    assert session.leased is True

    tokens = []

    def ensure_token(current):
        tokens.append(current.token)
        current.token = "fresh-jwt"
        current.paired_login = True

    monkeypatch.setattr(session_module.auth, "ensure_token", ensure_token)
    wait_for(lambda: session.disconnected)
    first = session.transport
    session.reconnect()

    assert first.closed is True
    assert tokens == [None]
    assert config.token == "fresh-jwt"
    assert session.leased is True
    assert len(created) == 2
    session.close()


def test_reconnect_keeps_an_explicit_service_token(monkeypatch):
    config = Config()
    config.token = "service-token"
    session = make_session(monkeypatch, config)
    session.transport.recv = lambda timeout=None: time.sleep(0.01)
    session.open()
    # A failed close and a live receiver must not stop the reconnect.
    session.transport.close = lambda: (_ for _ in ()).throw(OSError("close failed"))

    seen = []

    def ensure_token(current):
        seen.append(current.token)
        return current.token

    monkeypatch.setattr(session_module.auth, "ensure_token", ensure_token)
    session.reconnect()

    assert seen == ["service-token"]
    assert session.leased is False
    session.close()


def test_reconnect_refuses_a_closed_session_and_propagates_failures(monkeypatch):
    session = make_session(monkeypatch)
    assert session.disconnected is False
    session._closed = True
    with pytest.raises(TransportError, match="session is closed"):
        session.reconnect()

    opened = make_session(monkeypatch)
    opened.open()

    class BrokenTransport(FakeTransport):
        def connect(self):
            raise TransportError("cannot connect")

    monkeypatch.setattr(session_module, "Transport", BrokenTransport)
    monkeypatch.setattr(session_module.auth, "ensure_token", lambda config: None)
    with pytest.raises(TransportError, match="cannot connect"):
        opened.reconnect()


def test_stop_policy_reset_and_dispatch(monkeypatch, proto_bindings):
    monkeypatch.setattr(session_module.secrets, "token_hex", lambda size: "fixed")
    session = make_session(monkeypatch)
    session.transport.on_send = lease_responder(session)
    session.open(acquire=True)

    session.transport.on_send = action_responder(session, status="stopped")
    assert session.stop()["status"] == "stopped"
    assert session.stop_latched is True and session.leased is False

    session.transport.on_send = action_responder(session, status="failed", reason="hardware")
    with pytest.raises(TransportError, match="STOP_FAILED"):
        session.stop()

    session.transport.on_send = action_responder(session, status="cleared")
    assert session.clear_stop()["status"] == "cleared"
    assert session.stop_latched is False

    with pytest.raises(ProtoDependencyError):
        session.policy("follow", "start")
    with pytest.raises(ProtoDependencyError):
        session.reset()

    proto = make_session(monkeypatch, Config(transport="proto"))
    proto.open()
    proto.transport.on_send = action_responder(proto)
    assert proto.stop()["status"] == "ok"
    proto.transport.on_send = action_responder(proto, proto_response="policy_response")
    assert proto.policy("follow", "start")["type"] == "policy_response"
    proto.transport.on_send = action_responder(proto, proto_response="reset_response")
    assert proto.reset()["status"] == "ok"

    logged = []
    session.output = logged.append
    assert session.dispatch("help") == 0
    assert any("commands:" in line for line in logged)

    session.close()
    proto.close()
