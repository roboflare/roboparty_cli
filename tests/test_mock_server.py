"""The mock rp_server behind scripts/dev_run.sh and the e2e harness."""

import base64
import inspect
import json
import socket
import time
import urllib.error
import urllib.request

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from roboparty_cli import mock_server, pairing
from roboparty_cli.config import Config
from roboparty_cli.session import Session
from roboparty_cli.tui import TuiApp


@pytest.fixture(autouse=True)
def _bypass_http_proxies(monkeypatch):
    """Loopback traffic must never leave through a host proxy."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")


@pytest.fixture
def machine():
    pytest.importorskip(
        "websockets.sync.server",
        reason="the mock server requires the websockets sync server (websockets >= 11)",
    )
    server, thread, state = mock_server.serve()
    try:
        yield state
    finally:
        server.shutdown()
        thread.join(timeout=2)


def config_for(machine, **kwargs):
    return Config(host="127.0.0.1", port=machine.port, insecure_local=True,
                  token="dev", timeout=5, **kwargs)


def wait_for(predicate, timeout=2.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not met in time")


def test_build_parser_accepts_the_documented_flags():
    parser = mock_server.build_parser()
    args = parser.parse_args(["--mock", "--port", "9000"])
    assert args.mock is True
    assert args.port == 9000
    assert args.host == "127.0.0.1"
    # Telemetry is on by default so the documented telemetry recipe is not a no-op.
    assert args.telemetry is True
    assert parser.parse_args(["--no-telemetry"]).telemetry is False


def test_http_endpoints_and_unknown_paths(machine):
    with urllib.request.urlopen("http://127.0.0.1:{}/health".format(machine.port)) as response:
        assert json.loads(response.read().decode())["status"] == "ok"

    with pytest.raises(urllib.error.HTTPError) as failure:
        urllib.request.urlopen("http://127.0.0.1:{}/nope".format(machine.port))
    assert failure.value.code == 404
    assert any(request["path"] == "/nope" for request in machine.http_requests)


def test_session_lease_stop_and_telemetry(machine):
    machine.telemetry = True
    with Session(config_for(machine)) as session:
        assert session.leased is False
        assert session.acquire() is True
        wait_for(lambda: "battery" in session.telemetry_snapshot())
        session.send_control("stop")
        assert session.stop()["status"] == "stopped"

    assert {"type": "lease.acquire"} in machine.messages
    assert any(message.get("type") == "control" for message in machine.messages)
    assert any(request["path"] == "/ws-json" for request in machine.ws_requests)


def test_lease_expiry_is_pushed_and_the_session_takes_control_back(machine):
    """N1 regression: the mock releases control like rp_server, and the client notices."""
    machine.input_timeout_ms = 100
    session = Session(config_for(machine)).open()
    try:
        assert session.acquire() is True
        # Silence is not input: the mock announces the revocation itself.
        wait_for(lambda: not session.leased)
        notices = [message for message in list(session.messages.queue)
                   if message.get("type") == "lease" and message.get("status") == "expired"]
        assert notices and notices[0]["input_timeout_ms"] == 100

        # A held key takes the lease back instead of being rejected forever.
        assert session.acquire() is True
        session.send_control("forward")
        wait_for(lambda: any(message.get("type") == "control"
                             for message in machine.messages))
    finally:
        session.close()


def connect_without_proxy(url):
    """Open a websocket that bypasses any proxy, also on websockets < 14.

    `connect(..., proxy=None)` only exists from websockets 14 on; older
    releases forward unknown keywords to socket.create_connection, which
    raises TypeError there, so the fixture-cleared proxy env vars cover them.
    """
    from websockets.sync.client import connect

    if "proxy" in inspect.signature(connect).parameters:
        return connect(url, proxy=None)
    return connect(url)


def test_binary_frames_are_skipped(machine):
    url = "ws://127.0.0.1:{}/ws".format(machine.port)
    with connect_without_proxy(url) as websocket:
        websocket.send(b"\x00\x01")
        websocket.send(json.dumps({"type": "lease.acquire"}))
        assert json.loads(websocket.recv())["status"] == "acquired"
        websocket.send(json.dumps({"type": "heartbeat"}))
        assert json.loads(websocket.recv())["status"] == "heartbeat"
    assert {"type": "lease.acquire"} in machine.messages


def test_tui_commands_run_against_the_mock(machine):
    config = config_for(machine)
    session = Session(config).open()
    app = TuiApp(config, session)
    try:
        app.run_command("health")
        assert any('"status": "ok"' in line for line in app.log)

        app.run_command("move")
        assert any("error:" in line for line in app.log)
        assert app.running is True

        app.run_command("move stop")
        assert any("stopped" in line for line in app.log)
        wait_for(lambda: any(message.get("type") == "control" for message in machine.messages))
    finally:
        session.close()


def test_register_document_validates_the_payload():
    machine = mock_server.MockRobot()
    assert mock_server.register_document(machine, b"not json")[0] == 400
    assert mock_server.register_document(machine, b"\xff")[0] == 400
    status, document = mock_server.register_document(machine, b"[1]")
    assert status == 400 and "not an object" in document["error"]["message"]
    status, document = mock_server.register_document(
        machine, json.dumps({"code": "000000"}).encode())
    assert document["error"]["code"] == "PAIR_CODE_INVALID"
    status, document = mock_server.register_document(
        machine, json.dumps({"code": "E2E123", "appPublicKey": "!!"}).encode())
    assert document["error"]["code"] == "INVALID_PUBLIC_KEY"

    key = pairing.generate_app_key()
    status, document = mock_server.register_document(
        machine, json.dumps({"code": "E2E123", "appPublicKey": key.public_key_der_base64,
                             "deviceName": "cli"}).encode())
    assert status == 200
    assert document["appKeyId"] == key.app_key_id
    assert machine.paired[document["appKeyId"]]["device_name"] == "cli"
    assert machine.pair_requests[-1]["code"] == "E2E123"


def signed_challenge(private_key, device_id):
    signature = private_key.sign(
        "{}:{}".format(device_id, mock_server.CHALLENGE_CODE).encode("utf-8"),
        ec.ECDSA(hashes.SHA256()))
    return base64.b64encode(signature).decode("ascii")


def test_verified_challenge_checks_the_signature():
    machine = mock_server.MockRobot()
    assert mock_server.verified_challenge(machine, {"device_id": "nobody"}) is False
    assert mock_server.verified_challenge(machine, {"device_id": 7}) is False
    machine.paired["pending"] = {"public_key": None}
    assert mock_server.verified_challenge(machine, {"device_id": "pending"}) is False

    private_key = ec.generate_private_key(ec.SECP256R1())
    machine.paired["appkey"] = {
        "public_key": private_key.public_key(),
        "device_name": "cli",
    }
    good = {"device_id": "appkey", "signature": signed_challenge(private_key, "appkey")}
    assert mock_server.verified_challenge(machine, good) is True
    assert mock_server.verified_challenge(machine, dict(good, signature="!!")) is False
    wrong = {"device_id": "appkey",
             "signature": base64.b64encode(private_key.sign(
                 b"other", ec.ECDSA(hashes.SHA256()))).decode()}
    assert mock_server.verified_challenge(machine, wrong) is False


def test_auth_frames_answer_challenges_and_reject_bad_signatures():
    machine = mock_server.MockRobot()
    frames, authenticated = mock_server.auth_frames(
        {"type": "auth_request", "device_id": "x"}, machine, False)
    assert authenticated is False
    assert frames[0]["challenge_code"] == mock_server.CHALLENGE_CODE

    frames, authenticated = mock_server.auth_frames(
        {"type": "challenge_response", "device_id": "x", "signature": "!"}, machine, False)
    assert authenticated is False
    assert frames[0] == {"type": "auth_result", "ok": False, "reason": "bad signature"}

    frames, authenticated = mock_server.auth_frames({"type": "control"}, machine, True)
    assert frames is None and authenticated is True


class ChunkSocket:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    def recv(self, size):
        return self.chunks.pop(0) if self.chunks else b""


def test_decode_client_frame_handles_json_and_binary(proto_bindings):
    _, envelope_module = proto_bindings
    assert mock_server.decode_client_frame(b'{"type":"heartbeat"}') == {"type": "heartbeat"}

    control = envelope_module.Envelope()
    control.control.axes.add(axis=4, value=-0.5)
    control.control.buttons.add(button=3, state=2, id=7)
    decoded = mock_server.decode_client_frame(control.SerializeToString())
    assert decoded["type"] == "control"
    assert decoded["axes"] == [{"axis": 4, "value": -0.5}]
    assert decoded["buttons"] == [{"button": 3, "state": 2, "id": 7}]

    button = envelope_module.Envelope()
    button.button.button = 3
    button.button.state = 2
    button.button.id = 7
    decoded = mock_server.decode_client_frame(button.SerializeToString())
    assert (decoded["button"], decoded["state"], decoded["id"]) == (3, 2, 7)

    policy = envelope_module.Envelope()
    policy.policy_command.name = "walk"
    policy.policy_command.action = 1
    decoded = mock_server.decode_client_frame(policy.SerializeToString())
    assert (decoded["name"], decoded["action"]) == ("walk", 1)

    reset = envelope_module.Envelope()
    reset.reset.token = "jwt"
    assert mock_server.decode_client_frame(reset.SerializeToString())["token"] == "jwt"

    stop = envelope_module.Envelope()
    stop.stop.status = "request"
    stop.stop.request_id = "rid"
    decoded = mock_server.decode_client_frame(stop.SerializeToString())
    assert (decoded["status"], decoded["request_id"]) == ("request", "rid")

    lease = envelope_module.Envelope()
    lease.lease_command.action = 1
    lease.lease_command.request_id = "rid"
    decoded = mock_server.decode_client_frame(lease.SerializeToString())
    assert (decoded["action"], decoded["request_id"]) == (1, "rid")

    query = envelope_module.Envelope()
    query.query.what = 1
    decoded = mock_server.decode_client_frame(query.SerializeToString())
    assert decoded["type"] == "query" and "axes" not in decoded

    # An empty envelope and garbage that cannot be parsed are both dropped.
    assert mock_server.decode_client_frame(envelope_module.Envelope().SerializeToString()) is None
    assert mock_server.decode_client_frame(b"\x00\x01") is None


def test_handle_frame_mirrors_the_lease_rules():
    machine = mock_server.MockRobot()
    state = {"leased": False, "last_input": time.monotonic()}

    denied = mock_server.handle_frame(
        machine, state, {"type": "policy_command", "name": "walk", "action": 1})
    assert denied == [{"type": "error", "code": "LEASE_REQUIRED",
                       "message": "explicit lease.acquire required"}]

    # policy stop is short-circuited before the lease check.
    assert mock_server.handle_frame(
        machine, state, {"type": "policy_command", "name": "walk", "action": 2}) == [
        {"type": "policy_response", "name": "walk", "state": "STOPPED"}]
    assert mock_server.handle_frame(
        machine, state, {"type": "reset"})[0]["code"] == "LEASE_REQUIRED"

    acquired = mock_server.handle_frame(machine, state, {"type": "lease.acquire"})
    assert acquired[0]["status"] == "acquired"
    assert acquired[0]["ttl_ms"] == machine.lease_ttl_ms
    assert state["leased"] is True

    started = mock_server.handle_frame(
        machine, state, {"type": "policy_command", "name": "walk", "action": 1})
    assert started == [{"type": "policy_response", "name": "walk", "state": "RUNNING"}]
    stopped = mock_server.handle_frame(
        machine, state, {"type": "policy_command", "name": "walk", "action": 2})
    assert stopped[0]["state"] == "STOPPED"
    assert mock_server.handle_frame(machine, state, {"type": "reset"}) == [
        {"type": "reset_response", "status": "ok"}]

    # A paired app key has no admin scope, so `reset` can be refused.
    machine.forbid_admin = True
    assert mock_server.handle_frame(machine, state, {"type": "reset"}) == [
        {"type": "error", "code": "FORBIDDEN", "message": "admin scope required"}]
    machine.forbid_admin = False

    # Input frames are accepted silently from the holder, and they refresh the
    # input timeout that keeps the lease.
    state["last_input"] = 0.0
    assert mock_server.handle_frame(machine, state, {"type": "control"}) == []
    assert state["last_input"] > 0.0

    # stop is short-circuited before the lease check.
    assert mock_server.handle_frame(
        machine, state, {"type": "stop", "request_id": "rid"})[0]["status"] == "stopped"

    assert mock_server.handle_frame(machine, state, {"type": "lease.release"}) == [
        {"type": "lease", "status": "released"}]
    assert state["leased"] is False

    # A busy or stopped acquire leaves the session without the lease.
    machine.lease_status = "busy"
    assert mock_server.handle_frame(machine, state, {"type": "lease.acquire"})[0][
        "status"] == "busy"
    assert state["leased"] is False
    assert mock_server.handle_frame(
        machine, state, {"type": "policy_command", "name": "walk", "action": 1})[0][
        "code"] == "LEASE_REQUIRED"

    # Input from a session that does not own control is rejected, not ignored.
    assert mock_server.handle_frame(machine, state, {"type": "control"})[0][
        "code"] == "LEASE_REQUIRED"
    assert mock_server.handle_frame(machine, state, {"type": "button"})[0][
        "code"] == "LEASE_REQUIRED"

    # Unrelated fire-and-forget frames still produce no reply.
    assert mock_server.handle_frame(machine, state, {"type": "telemetry"}) == []


def test_lease_expired_matches_the_server_input_timeout():
    machine = mock_server.MockRobot()
    state = {"leased": False, "last_input": 0.0}
    assert mock_server.lease_expired(machine, state, now=10.0) == []
    assert state["leased"] is False

    state["leased"] = True
    state["last_input"] = 10.0
    assert mock_server.lease_expired(machine, state, now=10.0 + 0.1) == []
    notice = mock_server.lease_expired(machine, state, now=10.0 + 0.6)
    assert notice == [{
        "type": "lease",
        "status": "expired",
        "ttl_ms": machine.lease_ttl_ms,
        "input_timeout_ms": machine.input_timeout_ms,
    }]
    assert state["leased"] is False
    # The notice is announced once; the mock exercises it from its reader loop.
    assert mock_server.lease_expired(machine, state, now=10.0 + 1.0) == []


def test_read_request_handles_empty_and_split_bodies():
    assert mock_server.read_request(ChunkSocket([])) == (None, None)
    head, body = mock_server.read_request(ChunkSocket([
        b"POST /pair/register HTTP/1.1\r\nContent-Length: 10\r\n\r\nabc",
        b"defghij",
    ]))
    assert head.startswith(b"POST /pair/register")
    assert body == b"abcdefghij"
    truncated_head, truncated_body = mock_server.read_request(ChunkSocket([
        b"POST /pair/register HTTP/1.1\r\nContent-Length: 9\r\n\r\nabc",
    ]))
    assert truncated_head.startswith(b"POST ") and truncated_body == b"abc"


def test_pair_code_document_matches_the_server_payload():
    """The URI must parse exactly like one issued by rp_server: float seconds."""
    robot = mock_server.MockRobot()
    document = mock_server.pair_code_document(robot)
    assert document["code"] == mock_server.PAIR_CODE
    assert document["ttl"] == mock_server.PAIR_TTL
    assert isinstance(document["expiresAt"], float)
    assert document["expiresAt"] > time.time()

    payload = pairing.parse_pairing_uri(document["uri"])
    assert payload.code == mock_server.PAIR_CODE
    assert payload.expires_at == int(document["expiresAt"] * 1000)
    pairing.verify_pairing_payload(payload, robot.identity())


def test_http_endpoints_answer_pairing_requests(machine):
    base = "http://127.0.0.1:{}".format(machine.port)
    with pytest.raises(urllib.error.HTTPError) as unknown:
        urllib.request.urlopen(urllib.request.Request(base + "/nope", data=b"{}", method="POST"))
    assert unknown.value.code == 404

    code_request = urllib.request.Request(base + "/pair/code", data=b"", method="POST")
    with urllib.request.urlopen(code_request) as response:
        issued = json.loads(response.read().decode())
    assert pairing.parse_pairing_uri(issued["uri"]).code == mock_server.PAIR_CODE

    key = pairing.generate_app_key()
    request = urllib.request.Request(
        base + "/pair/register",
        data=json.dumps({"code": mock_server.PAIR_CODE,
                         "appPublicKey": key.public_key_der_base64,
                         "deviceName": "cli"}).encode(),
        method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request) as response:
        document = json.loads(response.read().decode())
    assert document["appKeyId"] == key.app_key_id
    assert document["appKeyId"] in machine.paired


def test_relay_ignores_a_client_that_disconnects_immediately(machine):
    socket.create_connection(("127.0.0.1", machine.port), timeout=2).close()
    time.sleep(0.05)
    with urllib.request.urlopen(
            "http://127.0.0.1:{}/health".format(machine.port), timeout=2) as response:
        assert json.loads(response.read().decode())["status"] == "ok"


def test_websocket_rejects_frames_until_authenticated(machine):
    machine.require_auth = True
    url = "ws://127.0.0.1:{}/ws-json".format(machine.port)
    with connect_without_proxy(url) as websocket:
        websocket.send(json.dumps({"type": "lease.acquire"}))
        assert json.loads(websocket.recv())["code"] == "UNAUTHORIZED"

        websocket.send(json.dumps({"type": "auth_request", "device_id": "nobody"}))
        assert json.loads(websocket.recv())["type"] == "challenge"

        websocket.send(json.dumps({
            "type": "challenge_response", "device_id": "nobody", "signature": "!"}))
        assert json.loads(websocket.recv())["ok"] is False
