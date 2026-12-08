import sys

import pytest
from conftest import FieldDescriptor, Message, MessageDescriptor, envelope_for

from roboparty_cli import protocol
from roboparty_cli.config import Config
from roboparty_cli.errors import (
    AuthError,
    LeaseError,
    ProtoDependencyError,
    StoppedError,
    TransportError,
)


class FakeTransport:
    def __init__(self):
        self.json_messages = []
        self.binary_messages = []

    def send_json(self, message):
        self.json_messages.append(message)

    def send_bytes(self, message):
        self.binary_messages.append(message)


def test_direction_axes_mapping():
    assert protocol.direction_axes("forward")["right_stick_y"] == -1.0
    assert protocol.direction_axes("back")["right_stick_y"] == 1.0
    assert protocol.direction_axes("left")["right_stick_x"] == -1.0
    assert protocol.direction_axes("right")["right_stick_x"] == 1.0
    assert protocol.direction_axes("stop") == {"right_stick_x": 0.0, "right_stick_y": 0.0}
    with pytest.raises(ValueError):
        protocol.direction_axes("diagonal")


def test_clamp_handles_nan_and_bounds():
    assert protocol.clamp(float("nan")) == 0.0
    assert protocol.clamp(5) == 1.0
    assert protocol.clamp(-5) == -1.0
    assert protocol.clamp(0.25) == 0.25


def test_json_control_uses_gateway_field_names():
    message = protocol.json_control(
        7,
        axes=protocol.direction_axes("forward", 0.5),
        buttons={"x": True, "a": False},
        timestamp=123,
    )
    assert message["type"] == "control"
    assert message["sequence"] == 7
    assert message["timestamp"] == 123
    assert message["right_stick_y"] == -0.5
    assert message["btn_x"] is True
    assert message["btn_a"] is False
    ignored = protocol.json_control(1, axes={"unknown": 1}, buttons={"ls": True}, timestamp=1)
    assert "unknown" not in ignored and "btn_ls" not in ignored


def test_json_lease_heartbeat_stop_and_button():
    assert protocol.json_lease("acquire") == {"type": "lease.acquire"}
    assert protocol.json_lease("release") == {"type": "lease.release"}
    with pytest.raises(ValueError):
        protocol.json_lease("steal")
    assert protocol.json_heartbeat() == {"type": "heartbeat"}
    assert protocol.json_stop("request")["status"] == "request"
    clear = protocol.json_stop("clear", "req-1")
    assert clear["status"] == "clear" and clear["request_id"] == "req-1"
    with pytest.raises(ValueError):
        protocol.json_stop("maybe")
    assert protocol.json_button(3, "a", True)["btn_a"] is True


def test_json_button_set_matches_the_gateway():
    assert protocol.JSON_BUTTON_NAMES == (
        "a", "b", "x", "y", "lb", "rb", "ltb", "rtb", "du", "dd", "dl", "dr")
    assert protocol.require_json_button("dr") == "dr"
    with pytest.raises(ProtoDependencyError, match="only available with --transport proto"):
        protocol.require_json_button("rs")
    with pytest.raises(ProtoDependencyError, match="only available with --transport proto"):
        protocol.require_json_button("start")


def test_normalise_status_accepts_enum_and_gateway_spellings():
    assert protocol.normalise_status("STATUS_ACQUIRED") == "acquired"
    assert protocol.normalise_status(" acquired ") == "acquired"
    assert protocol.normalise_status("STATUS_BUSY") == "busy"
    assert protocol.normalise_status(None) == ""


def test_decode_message_handles_json_and_raw():
    assert protocol.decode_message('{"type":"lease","status":"acquired"}') == {
        "type": "lease", "status": "acquired"}
    assert protocol.decode_message(b'{"type":"x"}')["type"] == "x"
    assert protocol.decode_message("not-json")["type"] == "raw"
    assert protocol.decode_message("123") == {"type": "raw", "data": 123}
    assert protocol.decode_message(b"123") == {"type": "raw", "data": 123}
    assert protocol.decode_message(7) == {"type": "raw", "data": 7}
    assert protocol.decode_message({"type": "dict"}) == {"type": "dict"}


def test_decode_message_falls_back_to_envelope(proto_bindings):
    _, envelope_module = proto_bindings
    envelope = envelope_for("battery", envelope_module)
    envelope.battery.voltage = 12.5
    decoded = protocol.decode_message(envelope.SerializeToString())
    assert decoded["type"] == "battery"
    assert decoded["voltage"] == 12.5


def test_error_from_message_maps_server_codes():
    assert isinstance(protocol.error_from_message({"type": "error", "code": "CONTROL_BUSY"}), LeaseError)
    assert isinstance(protocol.error_from_message({"type": "error", "code": "CONTROL_STOPPED"}), StoppedError)
    assert isinstance(protocol.error_from_message({"type": "error", "code": "LEASE_REQUIRED"}), LeaseError)
    # Pairing grants read+control only, so `reset` fails with FORBIDDEN (exit 3).
    assert isinstance(protocol.error_from_message({"type": "error", "code": "FORBIDDEN"}), AuthError)
    assert isinstance(protocol.error_from_message({"type": "lease", "status": "BUSY"}), LeaseError)
    assert isinstance(protocol.error_from_message({"type": "lease", "status": "CONTROL_STOPPED"}), StoppedError)
    assert isinstance(protocol.error_from_message({"type": "lease_response", "status": "stopped"}), StoppedError)
    assert isinstance(protocol.error_from_message({"type": "lease_response", "status": "STATUS_BUSY"}), LeaseError)
    assert isinstance(protocol.error_from_message({"type": "lease_response", "status": "STATUS_STOPPED"}), StoppedError)
    assert isinstance(protocol.error_from_message({"type": "error", "code": "BOOM"}), TransportError)
    assert isinstance(protocol.error_from_message({"type": "error"}), TransportError)
    assert protocol.error_from_message("not a message") is None
    assert protocol.error_from_message({"type": "lease", "status": "acquired"}) is None
    assert protocol.error_from_message({"type": "lease_response", "status": "STATUS_ACQUIRED"}) is None
    assert protocol.error_from_message({"type": "stop", "status": "stopped"}) is None


def test_send_message_routes_json_and_binary(proto_bindings):
    _, envelope_module = proto_bindings
    transport = FakeTransport()
    protocol.send_message(transport, {"type": "heartbeat"})
    protocol.send_message(transport, b"abc")
    envelope = envelope_for("error", envelope_module)
    envelope.error.message = "boom"
    protocol.send_message(transport, envelope)
    assert transport.json_messages == [{"type": "heartbeat"}]
    assert transport.binary_messages[0] == b"abc"
    assert protocol.decode_envelope(transport.binary_messages[1])["message"] == "boom"
    with pytest.raises(TypeError):
        protocol.send_message(transport, object())


def test_proto_wheel_is_required_when_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "roboparty.v1", None)
    with pytest.raises(ProtoDependencyError):
        protocol._pb2()


def test_proto_builders_cover_all_field_mappings(proto_bindings):
    commands, _ = proto_bindings
    config = Config(device_id="test-device")
    envelope = protocol.proto_control(
        config, 5,
        axes={**protocol.direction_axes("forward"), "unknown_axis": 2},
        buttons={"a": True, "unknown_button": True},
    )
    assert envelope.header.device_id == "test-device"
    assert envelope.header.sequence == 5
    assert envelope.header.timestamp_ms > 0
    assert envelope.WhichOneof("body") == "control"
    assert [item.axis for item in envelope.control.axes] == [
        commands.Axis.AXIS_RX, commands.Axis.AXIS_RY]
    assert envelope.control.buttons[0].state == commands.ButtonState.BUTTON_STATE_DOWN
    assert envelope.control.buttons[0].id == 5

    assert protocol.proto_button(config, 6, "b", False).button.state == (
        commands.ButtonState.BUTTON_STATE_UP)
    with pytest.raises(ValueError):
        protocol.proto_button(config, 6, "nope", True)

    assert protocol.proto_stop(config, 8, "request", "r8").stop.request_id == "r8"
    assert len(protocol.proto_stop(config, 9, "clear").stop.request_id) == 16
    started = protocol.proto_policy(config, 10, "follow", "start")
    assert started.policy_command.action == commands.PolicyCommand.ACTION_START
    stopped = protocol.proto_policy(config, 11, "follow", "stop")
    assert stopped.policy_command.action == commands.PolicyCommand.ACTION_STOP
    assert protocol.proto_reset(config, 13, "admin-token").reset.token == "admin-token"


def test_decode_envelope_covers_every_response_body(proto_bindings):
    _, envelope_module = proto_bindings
    envelope = envelope_module.Envelope()
    assert protocol.decode_envelope(envelope.SerializeToString()) == {"type": "empty"}

    error = envelope_for("error", envelope_module)
    error.error.message = "busy"
    assert protocol.decode_envelope(error.SerializeToString())["message"] == "busy"

    lease = envelope_for("lease_response", envelope_module)
    lease.lease_response.status = 1
    lease.lease_response.request_id = "req"
    lease.lease_response.ttl_ms = 1000
    lease.lease_response.message = "ok"
    decoded = protocol.decode_envelope(lease.SerializeToString())
    assert decoded["status"] == "STATUS_ACQUIRED" and decoded["ttl_ms"] == 1000

    stop = envelope_for("stop_ack", envelope_module)
    stop.stop_ack.status = "stopped"
    stop.stop_ack.request_id = "req"
    stop.stop_ack.state = 1
    stop.stop_ack.confirmed = True
    stop.stop_ack.reason = "operator"
    decoded = protocol.decode_envelope(stop.SerializeToString())
    assert decoded["state"].endswith("STOPPED") and decoded["confirmed"] is True

    button = envelope_for("button_ack", envelope_module)
    button.button_ack.id = 3
    button.button_ack.status = 1
    assert protocol.decode_envelope(button.SerializeToString())["id"] == 3

    conn = envelope_for("conn", envelope_module)
    conn.conn.connected = True
    conn.conn.hardware_ok = True
    conn.conn.protocol_version = 2
    conn.conn.features.append("telemetry")
    decoded = protocol.decode_envelope(conn.SerializeToString())
    assert decoded["features"] == ["telemetry"]

    policy = envelope_for("policy_response", envelope_module)
    policy.policy_response.name = "follow"
    policy.policy_response.state = 2
    policy.policy_response.message = "stopped"
    assert protocol.decode_envelope(policy.SerializeToString())["state"].endswith("STOPPED")

    battery = envelope_for("battery", envelope_module)
    battery.battery.voltage = 12.0
    battery.battery.current = 1.0
    battery.battery.soc = 80
    battery.battery.temp = 30
    decoded = protocol.decode_envelope(battery.SerializeToString())
    assert decoded["soc"] == 80

    imu = envelope_for("imu", envelope_module)
    imu.imu.w, imu.imu.x, imu.imu.y, imu.imu.z = 1, 0, 0, 0
    imu.imu.gx, imu.imu.gy, imu.imu.gz = 0.1, 0.2, 0.3
    imu.imu.ax, imu.imu.ay, imu.imu.az = 0.4, 0.5, 0.6
    imu.imu.temperature = 42
    decoded = protocol.decode_envelope(imu.SerializeToString())
    assert decoded["quat"] == [1, 0, 0, 0]
    assert decoded["ang_vel"] == [0.1, 0.2, 0.3]
    assert decoded["lin_acc"] == [0.4, 0.5, 0.6] and decoded["temp"] == 42

    motors = envelope_for("motors", envelope_module)
    motors.motors.motors.add(id=1, position=2, speed=3, temperature=4, error=0)
    decoded = protocol.decode_envelope(motors.SerializeToString())
    assert decoded["id"] == [1] and decoded["error"] == [0]

    control = protocol.proto_control(Config(), 1, axes=protocol.direction_axes("stop"))
    assert protocol.decode_envelope(control.SerializeToString())["type"] == "control"


def test_enum_name_falls_back_for_missing_descriptor(proto_bindings):
    _, envelope_module = proto_bindings
    message = envelope_module.Envelope().control
    assert protocol._enum_name(message, "missing") == ""


def test_enum_name_falls_back_for_non_enum_field():
    class Plain(Message):
        DESCRIPTOR = MessageDescriptor({"status": FieldDescriptor()})

    assert protocol._enum_name(Plain(status="raw"), "status") == "raw"
