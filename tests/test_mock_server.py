"""The mock rp_server behind scripts/dev_run.sh and the e2e harness."""

import inspect
import json
import urllib.error
import urllib.request

import pytest

from roboparty_cli import mock_server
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
