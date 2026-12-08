"""Black-box CLI tests against the local fake robot server."""

import json

import pytest
from conftest import run_cli

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("command,path,fragment", [
    ("health", "/health", '"status": "ok"'),
    ("identity", "/identity", "roboto-origin"),
    ("status", "/api/status", '"state": "idle"'),
    ("sysinfo", "/sysinfo", '"version": "1.0"'),
])
def test_http_commands_over_real_http(robot, command, path, fragment):
    result = run_cli(robot, command)
    assert result.returncode == 0, result.stderr
    assert fragment in result.stdout
    assert any(
        request["path"] == path and request["authorization"] == "Bearer e2e-token"
        for request in robot.http_requests
    )


def test_json_output_and_tls_pin_mismatch(robot):
    result = run_cli(robot, "--json", "health")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "ok", "uptime_s": 12}

    rejected = run_cli(robot, "identity", pin="deadbeef")
    assert rejected.returncode == 3
    assert "TLS pin mismatch" in rejected.stderr


def test_lease_acquire_over_real_websocket(robot):
    result = run_cli(robot, "lease", "acquire")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "acquired"}
    assert {"type": "lease.acquire"} in robot.messages
    assert {"type": "lease.release"} in robot.messages
    assert any(request["path"] == "/ws-json" for request in robot.ws_requests)
    assert any(
        request["authorization"] == "Bearer e2e-token"
        for request in robot.ws_requests
    )


def test_proto_transport_leases_with_json_frames(robot):
    """The server only accepts JSON lease frames on /ws; a binary body gets LEASE_REQUIRED."""
    result = run_cli(robot, "--json", "--transport", "proto", "lease", "acquire")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "acquired"}
    assert any(request["path"] == "/ws" for request in robot.ws_requests)
    # The mock only records text frames it can parse, so this proves the frame was JSON.
    assert {"type": "lease.acquire"} in robot.messages
    assert {"type": "lease.release"} in robot.messages


def test_move_sends_control_then_stop(robot):
    result = run_cli(robot, "move", "forward", "--duration", "0.1", "--speed", "0.5")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "moved"
    controls = [message for message in robot.messages if message.get("type") == "control"]
    assert any(message["right_stick_y"] == -0.5 for message in controls)
    assert controls[-1]["right_stick_y"] == 0.0


def test_button_and_enable_sequences(robot):
    pressed = run_cli(robot, "button", "x", "--hold", "0")
    assert pressed.returncode == 0, pressed.stderr
    assert json.loads(pressed.stdout) == {"status": "pressed", "button": "x"}
    button_states = [
        message["btn_x"] for message in robot.messages if "btn_x" in message
    ]
    assert button_states == [True, False]

    robot.messages.clear()
    enabled = run_cli(robot, "enable")
    assert enabled.returncode == 0, enabled.stderr
    assert json.loads(enabled.stdout)["sequence"] == ["x", "a", "b"]
    down_events = [
        key for message in robot.messages
        for key in ("btn_x", "btn_a", "btn_b")
        if message.get(key) is True
    ]
    assert down_events == ["btn_x", "btn_a", "btn_b"]


def test_move_stop_is_not_blocked_by_another_lease_holder(robot):
    robot.lease_status = "busy"
    robot.messages.clear()
    result = run_cli(robot, "move", "stop")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "stopped"
    assert not any(message.get("type") == "lease.acquire" for message in robot.messages)
    assert any(message.get("type") == "control" for message in robot.messages)


def test_estop_and_clear_roundtrip(robot):
    stopped = run_cli(robot, "estop")
    assert stopped.returncode == 0, stopped.stderr
    assert json.loads(stopped.stdout)["status"] == "stopped"
    request = next(message for message in robot.messages if message.get("type") == "stop")
    assert request["status"] == "request"

    robot.messages.clear()
    robot.stop_status = "cleared"
    cleared = run_cli(robot, "estop-clear")
    assert cleared.returncode == 0, cleared.stderr
    assert json.loads(cleared.stdout)["status"] == "cleared"
    assert any(
        message.get("type") == "stop" and message.get("status") == "clear"
        for message in robot.messages
    )


def test_telemetry_stream_filters_message_types(robot):
    robot.telemetry = True
    result = run_cli(robot, "telemetry", "--duration", "0.2", "--types", "battery")
    assert result.returncode == 0, result.stderr
    assert '"type": "battery"' in result.stdout
    assert '"type": "imu"' not in result.stdout


def test_board_command_runs_local_script(robot, tmp_path):
    script = tmp_path / "motors_py_example.py"
    script.write_text('print("BOARD_SCRIPT_RAN")\n', encoding="utf-8")
    result = run_cli(robot, "--sample-dir", str(tmp_path), "board", "motors")
    assert result.returncode == 0, result.stderr
    assert "BOARD_SCRIPT_RAN" in result.stdout
    assert "running" in result.stdout


def test_error_exit_codes(robot):
    proto = run_cli(robot, "policy", "start", "--name", "follow")
    assert proto.returncode == 7
    assert "require --transport proto" in proto.stderr

    robot.lease_status = "stopped"
    stopped = run_cli(robot, "lease", "acquire")
    assert stopped.returncode == 5
    assert "CONTROL_STOPPED" in stopped.stderr

    invalid = run_cli(robot, "--port", "-1", "health")
    assert invalid.returncode == 2
    assert "port must be between 1 and 65535" in invalid.stderr
