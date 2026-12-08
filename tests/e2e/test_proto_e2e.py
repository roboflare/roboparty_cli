"""Black-box proto tests: binary /ws commands against the mock's lease rules.

These need the real ``roboparty_proto`` bindings (``-m proto``), because the CLI
only emits binary ``Envelope`` frames when the generated modules import.
"""

import json

import pytest
from conftest import run_cli

pytest.importorskip("roboparty.v1.envelope_pb2", reason="needs the roboparty_proto wheel")

pytestmark = [pytest.mark.e2e, pytest.mark.proto]


def frame_kinds(robot):
    return [message.get("type") for message in robot.messages]


def test_policy_start_acquires_the_lease_first(robot):
    result = run_cli(robot, "--transport", "proto", "--json",
                     "policy", "start", "--name", "walk")
    assert result.returncode == 0, result.stderr
    kinds = frame_kinds(robot)
    assert kinds.index("lease.acquire") < kinds.index("policy_command")
    command = next(message for message in robot.messages
                   if message.get("type") == "policy_command")
    assert command["name"] == "walk"
    assert command["action"] == 1
    assert json.loads(result.stdout)["state"] == "RUNNING"


def test_policy_stop_is_not_gated_on_the_lease(robot):
    result = run_cli(robot, "--transport", "proto", "policy", "stop", "--name", "walk")
    assert result.returncode == 0, result.stderr
    assert "lease.acquire" not in frame_kinds(robot)
    command = next(message for message in robot.messages
                   if message.get("type") == "policy_command")
    assert command["action"] == 2
    assert "STOPPED" in result.stdout


def test_reset_acquires_the_lease_first(robot):
    result = run_cli(robot, "--transport", "proto", "reset")
    assert result.returncode == 0, result.stderr
    kinds = frame_kinds(robot)
    assert kinds.index("lease.acquire") < kinds.index("reset")
    assert "ok" in result.stdout


def test_reset_without_admin_scope_exits_with_the_auth_code(robot):
    """Pairing never grants admin, so FORBIDDEN must be exit 3, not a transport error."""
    robot.forbid_admin = True
    refused = run_cli(robot, "--transport", "proto", "reset")
    assert refused.returncode == 3
    assert "FORBIDDEN" in refused.stderr
    assert "admin scope required" in refused.stderr


def test_lease_required_maps_to_the_lease_exit_code(robot):
    """A server that refuses the lease must yield exit 4, not a transport error."""
    robot.reject_lease = True
    refused = run_cli(robot, "--transport", "proto", "policy", "start", "--name", "walk")
    assert refused.returncode == 4
    assert "LEASE_REQUIRED" in refused.stderr

    # policy stop is short-circuited before the server's lease check.
    stopped = run_cli(robot, "--transport", "proto", "policy", "stop", "--name", "walk")
    assert stopped.returncode == 0, stopped.stderr


def test_telemetry_decodes_text_frames_on_the_proto_socket(robot):
    """rp_server pushes telemetry as JSON even on /ws, so the decoder must fall back."""
    robot.telemetry = True
    result = run_cli(robot, "--transport", "proto", "--json", "telemetry",
                     "--duration", "0.2", "--types", "battery,imu")
    assert result.returncode == 0, result.stderr
    kinds = [json.loads(line)["type"] for line in result.stdout.splitlines() if line.strip()]
    assert kinds and set(kinds) <= {"battery", "imu"}
    assert frame_kinds(robot).count("lease.acquire") >= 1
    assert any(request["path"] == "/ws" for request in robot.ws_requests)
