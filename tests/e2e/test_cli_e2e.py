"""Black-box CLI tests against the local fake robot server."""

import base64
import json
import stat
import time

import pytest
from conftest import fetch_pairing_uri, run_cli

from roboparty_cli import __version__, pairing

pytestmark = pytest.mark.e2e


def test_version_flag_reports_the_package_version(robot):
    result = run_cli(robot, "--version")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "roboparty {}".format(__version__)


@pytest.mark.parametrize("board_command,script", [
    ("imu", "imu_py_example.py"),
    ("set-zero", "set_zero.py"),
])
def test_board_non_motion_scripts_forward_extra_arguments(robot, tmp_path,
                                                          board_command, script):
    path = tmp_path / script
    path.write_text("import sys\nprint('ARGV:' + ' '.join(sys.argv[1:]))\n", encoding="utf-8")
    result = run_cli(robot, "--sample-dir", str(tmp_path), "board", board_command,
                     "--rate", "50", "--verbose")
    assert result.returncode == 0, result.stderr
    assert "ARGV:--rate 50 --verbose" in result.stdout


def test_reset_over_json_transport_requires_the_proto_transport(robot):
    result = run_cli(robot, "reset")
    assert result.returncode == 7
    assert "requires --transport proto" in result.stderr
    assert not any(message.get("type") == "reset" for message in robot.messages)


def test_lease_release_and_status_are_one_shot(robot):
    released = run_cli(robot, "--json", "lease", "release")
    assert released.returncode == 0, released.stderr
    assert json.loads(released.stdout) == {"status": "released"}
    # A standalone release owns nothing, so it must not talk to the server.
    assert not any(message.get("type") == "lease.release" for message in robot.messages)

    status = run_cli(robot, "--json", "lease", "status")
    assert status.returncode == 0, status.stderr
    document = json.loads(status.stdout)
    assert document["status"] == "unknown"
    assert "one-shot" in document["detail"]


def test_telemetry_without_types_streams_every_reported_kind(robot):
    robot.telemetry = True
    result = run_cli(robot, "--json", "telemetry", "--duration", "0.2")
    assert result.returncode == 0, result.stderr
    kinds = {json.loads(line)["type"] for line in result.stdout.splitlines() if line.strip()}
    assert kinds == {"battery", "imu"}


def test_telemetry_ignores_unknown_types(robot):
    robot.telemetry = True
    result = run_cli(robot, "--json", "telemetry", "--duration", "0.2", "--types", "lidar")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_telemetry_warns_instead_of_failing_when_the_lease_is_lost(robot):
    """rp_server answers `expired` instead of `acquired`: telemetry must degrade."""
    robot.telemetry = True
    robot.lease_status = "expired"
    result = run_cli(robot, "--timeout", "0.5", "telemetry", "--duration", "0.2",
                     "--types", "battery")
    assert result.returncode == 0, result.stderr
    assert "warning: LEASE_EXPIRED" in result.stderr
    assert "telemetry may be unavailable" in result.stderr
    assert '"type": "battery"' in result.stdout


def test_pair_records_the_requested_device_name(robot, tmp_path):
    robot.require_auth = True
    pair_file = tmp_path / "paired.json"
    issued = fetch_pairing_uri(robot)
    paired = run_cli(robot, "pair", "--uri", issued["uri"], "--device-name", "rdk-x5",
                     token=None, pair_file=pair_file)
    assert paired.returncode == 0, paired.stderr
    assert robot.pair_requests[-1]["deviceName"] == "rdk-x5"
    entry = json.loads(pair_file.read_text(encoding="utf-8"))
    assert entry["robots"]["127.0.0.1:{}".format(robot.port)]["deviceName"] == "rdk-x5"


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


def pairing_uri(robot, **overrides):
    """A locally built URI for the negative cases (expired / tampered payloads)."""
    data = {
        "version": 1,
        "code": "E2E123",
        "expiresAt": int(time.time() * 1000) + 600000,
        "tlsEnabled": True,
        "tlsSpkiSha256": "sha256:AA:BB",
        "deviceSpkiSha256": robot.device_spki_sha256,
        "softwareSn": "sn",
        "serial": "serial",
        "machineId": "machine",
    }
    data.update(overrides)
    signature = robot.device_key.sign(pairing.canonical_payload(data).encode("utf-8"))
    data["signature"] = base64.b64encode(signature).decode("ascii")
    blob = json.dumps(data, separators=(",", ":")).encode("utf-8")
    return "roboparty://pair?data=" + base64.urlsafe_b64encode(blob).decode("ascii").rstrip("=")


def test_pairing_unlocks_token_less_commands(robot, tmp_path):
    """The whole pairing contract: /pair/code -> register -> JWT -> HTTP and WS control."""
    robot.require_auth = True
    pair_file = tmp_path / "paired.json"
    robot_file_key = "127.0.0.1:{}".format(robot.port)

    issued = fetch_pairing_uri(robot)
    # rp_server signs time.time() + ttl: float seconds, not milliseconds.
    assert isinstance(issued["expiresAt"], float)
    assert pairing.parse_pairing_uri(issued["uri"]).expires_at == int(issued["expiresAt"] * 1000)

    paired = run_cli(robot, "pair", "--uri", issued["uri"], token=None, pair_file=pair_file)
    assert paired.returncode == 0, paired.stderr
    assert "paired with {}".format(robot_file_key) in paired.stdout
    assert "E2E123" not in paired.stdout + paired.stderr

    stored = json.loads(pair_file.read_text(encoding="utf-8"))
    entry = stored["robots"][robot_file_key]
    assert entry["appKeyId"] in robot.paired
    assert entry["tlsPin"] == "aabb"
    assert stat.S_IMODE(pair_file.stat().st_mode) == 0o600
    assert robot.pair_requests[-1]["code"] == "E2E123"
    assert robot.pair_requests[-1]["deviceName"] == "roboparty-cli"
    # The store holds key material only: no pairing code, no signature, no JWT.
    assert not {"code", "signature", "token"} & set(entry)

    again = run_cli(robot, "pair", "--uri", fetch_pairing_uri(robot)["uri"],
                    token=None, pair_file=pair_file)
    assert again.returncode == 2
    assert "already paired" in again.stderr

    forced = run_cli(robot, "pair", "--uri", fetch_pairing_uri(robot)["uri"], "--force",
                     token=None, pair_file=pair_file)
    assert forced.returncode == 0, forced.stderr
    assert "robot replaced {}".format(entry["appKeyId"]) in forced.stdout
    rotated = json.loads(pair_file.read_text(encoding="utf-8"))
    assert list(rotated["robots"]) == [robot_file_key]
    rotated_id = rotated["robots"][robot_file_key]["appKeyId"]
    assert rotated_id != entry["appKeyId"]
    assert rotated_id in robot.paired
    assert "e2e-jwt" not in pair_file.read_text(encoding="utf-8")

    health = run_cli(robot, "health", token=None, pair_file=pair_file)
    assert health.returncode == 0, health.stderr
    # /health is public, so it must not carry (or need) a token.
    assert any(request["path"] == "/health" and request["authorization"] is None
               for request in robot.http_requests)

    status = run_cli(robot, "--json", "status", token=None, pair_file=pair_file)
    assert status.returncode == 0, status.stderr
    assert json.loads(status.stdout)["state"] == "idle"
    assert "e2e-jwt" not in status.stdout + status.stderr
    assert any(request["path"] == "/api/status" and request["authorization"] == "Bearer e2e-jwt"
               for request in robot.http_requests)

    # An explicit service token still wins over the paired key.
    override = run_cli(robot, "--json", "--token", "service-token", "status",
                       pair_file=pair_file)
    assert override.returncode == 0, override.stderr
    assert any(request["path"] == "/api/status"
               and request["authorization"] == "Bearer service-token"
               for request in robot.http_requests)

    robot.messages.clear()
    lease = run_cli(robot, "--transport", "proto", "lease", "acquire",
                    token=None, pair_file=pair_file)
    assert lease.returncode == 0, lease.stderr
    kinds = [message.get("type") for message in robot.messages]
    assert kinds.index("auth_request") < kinds.index("challenge_response")
    assert kinds.index("challenge_response") < kinds.index("lease.acquire")

    forgot = run_cli(robot, "pair", "--forget", token=None, pair_file=pair_file)
    assert forgot.returncode == 0
    assert "forgot pairing for {}".format(robot_file_key) in forgot.stdout

    denied = run_cli(robot, "lease", "acquire", token=None, pair_file=pair_file)
    assert denied.returncode == 2
    assert "roboparty pair --uri" in denied.stderr


def test_stored_pin_removes_the_missing_pin_warning(robot, tmp_path):
    """F2: the pin recorded by `pair` must be reused by later commands."""
    robot.require_auth = True
    pair_file = tmp_path / "paired.json"
    issued = fetch_pairing_uri(robot)
    paired = run_cli(robot, "pair", "--uri", issued["uri"], token=None, pair_file=pair_file)
    assert paired.returncode == 0, paired.stderr

    result = run_cli(robot, "--json", "lease", "acquire", token=None,
                     pair_file=pair_file, pin=None, transport="proto")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "acquired"}
    assert "no TLS pin configured" not in result.stderr


def test_pin_warning_is_printed_once_when_no_pin_is_stored(robot, tmp_path):
    """F6: challenge_login caches /identity, so there is a single warning."""
    robot.require_auth = True
    pair_file = tmp_path / "paired.json"
    issued = fetch_pairing_uri(robot)
    paired = run_cli(robot, "pair", "--uri", issued["uri"], token=None, pair_file=pair_file)
    assert paired.returncode == 0, paired.stderr

    document = json.loads(pair_file.read_text(encoding="utf-8"))
    entry = document["robots"]["127.0.0.1:{}".format(robot.port)]
    del entry["tlsPin"]
    pair_file.write_text(json.dumps(document), encoding="utf-8")

    result = run_cli(robot, "--json", "lease", "acquire", token=None,
                     pair_file=pair_file, pin=None)
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("no TLS pin configured") == 1


def test_pairing_rejects_a_uri_the_robot_did_not_sign(robot, tmp_path):
    uri = pairing_uri(robot)
    payload = uri.split("data=", 1)[1]
    blob = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    blob["softwareSn"] = "tampered-after-signing"
    tampered = base64.urlsafe_b64encode(
        json.dumps(blob, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    result = run_cli(robot, "pair", "--uri", "roboparty://pair?data=" + tampered,
                     token=None, pair_file=tmp_path / "paired.json")
    assert result.returncode == 3
    assert "signature does not match" in result.stderr
    assert not (tmp_path / "paired.json").exists()


def test_pairing_rejects_an_expired_uri_before_any_request(robot, tmp_path):
    pair_file = tmp_path / "paired.json"
    result = run_cli(robot, "pair", "--uri", pairing_uri(robot, expiresAt=1),
                     token=None, pair_file=pair_file)
    assert result.returncode == 3
    assert "expired" in result.stderr
    assert not pair_file.exists()
    # Nothing was sent: the code never left the process.
    assert robot.pair_requests == []


def test_damaged_credentials_fail_closed_and_forget_repairs(robot, tmp_path):
    pair_file = tmp_path / "paired.json"
    pair_file.write_text("{not json", encoding="utf-8")

    status = run_cli(robot, "--json", "status", token=None, pair_file=pair_file)
    assert status.returncode == 3
    assert "not a readable credential file" in status.stderr
    assert "pair --forget" in status.stderr

    # Public endpoints keep working: a broken store only blocks credentialed calls.
    health = run_cli(robot, "health", token=None, pair_file=pair_file)
    assert health.returncode == 0, health.stderr

    # --pair-file is honoured as a global flag, not only through the env var.
    forgot = run_cli(robot, "--pair-file", str(pair_file), "pair", "--forget", token=None)
    assert forgot.returncode == 0, forgot.stderr
    assert "forgot pairing for 127.0.0.1:{}".format(robot.port) in forgot.stdout
    assert not pair_file.exists()

    assert "no stored pairing" in run_cli(
        robot, "pair", "--forget", token=None, pair_file=pair_file).stdout

    anonymous = run_cli(robot, "--json", "status", token=None, pair_file=pair_file)
    assert anonymous.returncode == 2
    assert "roboparty pair --uri" in anonymous.stderr


def test_websocket_pin_mismatch_never_opens_a_socket(robot):
    result = run_cli(robot, "lease", "acquire", pin="deadbeef")
    assert result.returncode == 3
    assert "TLS pin mismatch" in result.stderr
    # The identity check runs first, so no WebSocket upgrade may be attempted.
    assert any(request["path"] == "/identity" for request in robot.http_requests)
    assert robot.ws_requests == []


def test_server_errors_map_to_transport_exit_codes(robot):
    robot.http_errors["/api/status"] = 503
    result = run_cli(robot, "--json", "status")
    assert result.returncode == 6
    assert "HTTP 503" in result.stderr
    # --json keeps stdout machine-readable even when the request fails.
    assert result.stdout == ""


def test_estop_blocks_the_next_movement(robot):
    robot.stop_status = "stopped"
    robot.lease_status = "stopped"
    assert run_cli(robot, "estop").returncode == 0

    refused = run_cli(robot, "move", "forward", "--duration", "0.1")
    assert refused.returncode == 5
    assert "CONTROL_STOPPED" in refused.stderr
    assert "roboparty estop-clear" in refused.stderr
    assert not any(message.get("type") == "control" for message in robot.messages)

    # Clearing the latch restores movement.
    robot.stop_status = "cleared"
    robot.lease_status = "acquired"
    assert run_cli(robot, "estop-clear").returncode == 0
    moved = run_cli(robot, "move", "forward", "--duration", "0.1")
    assert moved.returncode == 0, moved.stderr
    assert json.loads(moved.stdout)["status"] == "moved"


def test_telemetry_json_is_one_object_per_line(robot):
    robot.telemetry = True
    result = run_cli(robot, "--json", "telemetry", "--duration", "0.2",
                     "--types", "battery,imu")
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert lines
    messages = [json.loads(line) for line in lines]
    assert {message["type"] for message in messages} == {"battery", "imu"}


def test_board_motion_forwards_flags_to_the_script(robot, tmp_path):
    script = tmp_path / "motion_player.py"
    script.write_text("import sys\nprint('ARGV:' + ' '.join(sys.argv[1:]))\n", encoding="utf-8")
    result = run_cli(robot, "--sample-dir", str(tmp_path), "board", "motion",
                     "--motion_file", "walk.npz", "--config_file", "robot.yaml",
                     "--speed", "0.5", "--usd2urdf")
    assert result.returncode == 0, result.stderr
    assert ("ARGV:--motion_file walk.npz --config_file robot.yaml "
            "--speed 0.5 --usd2urdf") in result.stdout
