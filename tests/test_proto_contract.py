"""Contract tests against the real ``roboparty.v1`` bindings (``-m proto``).

The unit tests in ``conftest.py`` use a registry-backed wire format, so they
cannot prove the CLI agrees with the authoritative schema. These tests serialize
with the generated modules and decode with the client, which is what caught the
"CLI validates its own assumptions" class of bug.
"""

import pytest

envelope_pb2 = pytest.importorskip(
    "roboparty.v1.envelope_pb2", reason="needs the roboparty_proto wheel (-m proto)")

from roboparty.v1 import commands_pb2, responses_pb2  # noqa: E402

from roboparty_cli import protocol  # noqa: E402
from roboparty_cli.config import Config  # noqa: E402
from roboparty_cli.errors import LeaseError, StoppedError  # noqa: E402

pytestmark = pytest.mark.proto


def round_trip(envelope):
    return envelope_pb2.Envelope.FromString(envelope.SerializeToString())


def test_control_frame_matches_the_authoritative_schema():
    envelope = round_trip(protocol.proto_control(
        Config(device_id="cli"), 7,
        axes={"right_stick_y": -0.5, "left_stick_x": 0.25},
        buttons={"x": True, "ls": False},
    ))
    assert envelope.WhichOneof("body") == "control"
    assert envelope.header.sequence == 7
    assert envelope.header.device_id == "cli"
    axes = {item.axis: item.value for item in envelope.control.axes}
    assert axes[commands_pb2.Axis.AXIS_RY] == pytest.approx(-0.5)
    assert axes[commands_pb2.Axis.AXIS_LX] == pytest.approx(0.25)
    buttons = {item.button: item.state for item in envelope.control.buttons}
    assert buttons[commands_pb2.Button.BUTTON_X] == commands_pb2.ButtonState.BUTTON_STATE_DOWN
    assert buttons[commands_pb2.Button.BUTTON_LS] == commands_pb2.ButtonState.BUTTON_STATE_UP


def test_command_bodies_use_the_real_message_types():
    button = round_trip(protocol.proto_button(Config(), 3, "mode", True))
    assert button.WhichOneof("body") == "button"
    assert button.button.button == commands_pb2.Button.BUTTON_MODE
    assert button.button.state == commands_pb2.ButtonState.BUTTON_STATE_DOWN
    assert button.button.id == 3

    started = round_trip(protocol.proto_policy(Config(), 4, "walk", "start"))
    assert started.WhichOneof("body") == "policy_command"
    assert started.policy_command.name == "walk"
    assert started.policy_command.action == commands_pb2.PolicyCommand.ACTION_START
    stopped = round_trip(protocol.proto_policy(Config(), 5, "walk", "stop"))
    assert stopped.policy_command.action == commands_pb2.PolicyCommand.ACTION_STOP

    # ResetCommand.token exists in the authoritative schema.
    reset = round_trip(protocol.proto_reset(Config(), 6, token="jwt"))
    assert reset.WhichOneof("body") == "reset"
    assert reset.reset.token == "jwt"

    stop = round_trip(protocol.proto_stop(Config(), 7, "request", "rid"))
    assert stop.WhichOneof("body") == "stop"
    assert (stop.stop.status, stop.stop.request_id) == ("request", "rid")


def test_decoding_real_server_frames_maps_to_the_cli_errors():
    def envelope_with(status):
        envelope = envelope_pb2.Envelope()
        envelope.header.timestamp_ms = 11
        envelope.header.sequence = 3
        envelope.lease_response.status = status
        return envelope.SerializeToString()

    decoded = protocol.decode_message(
        envelope_with(responses_pb2.LeaseResponse.STATUS_BUSY))
    assert decoded["type"] == "lease_response"
    assert decoded["status"] == "STATUS_BUSY"
    assert decoded["sequence"] == 3
    assert isinstance(protocol.error_from_message(decoded), LeaseError)

    stopped = protocol.decode_message(
        envelope_with(responses_pb2.LeaseResponse.STATUS_STOPPED))
    assert isinstance(protocol.error_from_message(stopped), StoppedError)


def test_decoding_real_response_bodies():
    policy = envelope_pb2.Envelope()
    policy.policy_response.name = "walk"
    policy.policy_response.state = responses_pb2.PolicyResponse.STATE_RUNNING
    decoded = protocol.decode_message(policy.SerializeToString())
    assert decoded["state"] == "STATE_RUNNING"
    assert decoded["name"] == "walk"

    ack = envelope_pb2.Envelope()
    ack.button_ack.id = 9
    ack.button_ack.status = responses_pb2.RESPONSE_STATUS_OK
    decoded = protocol.decode_message(ack.SerializeToString())
    assert (decoded["id"], decoded["status"]) == (9, "RESPONSE_STATUS_OK")

    failure = envelope_pb2.Envelope()
    failure.error.code = 44
    failure.error.message = "boom"
    decoded = protocol.decode_message(failure.SerializeToString())
    assert (decoded["code"], decoded["message"]) == (44, "boom")

    telemetry = envelope_pb2.Envelope()
    telemetry.battery.voltage = 12.5
    telemetry.battery.soc = 80
    decoded = protocol.decode_message(telemetry.SerializeToString())
    assert decoded["type"] == "battery"
    assert decoded["voltage"] == pytest.approx(12.5)

    imu = envelope_pb2.Envelope()
    imu.imu.w = 1.0
    imu.imu.gz = 0.5
    decoded = protocol.decode_message(imu.SerializeToString())
    assert decoded["quat"] == [1.0, 0.0, 0.0, 0.0]
    assert decoded["ang_vel"] == [0.0, 0.0, 0.5]

    motors = envelope_pb2.Envelope()
    motor = motors.motors.motors.add()
    motor.id = 2
    motor.error = 7
    decoded = protocol.decode_message(motors.SerializeToString())
    assert decoded["id"] == [2]
    assert decoded["error"] == [7]
