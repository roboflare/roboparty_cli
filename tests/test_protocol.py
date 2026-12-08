import pytest

from roboparty_cli import protocol
from roboparty_cli.errors import LeaseError, StoppedError, TransportError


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


def test_json_lease_heartbeat_stop_and_button():
    assert protocol.json_lease("acquire") == {"type": "lease.acquire"}
    assert protocol.json_lease("release") == {"type": "lease.release"}
    assert protocol.json_heartbeat() == {"type": "heartbeat"}
    assert protocol.json_stop("request")["status"] == "request"
    assert protocol.json_stop("clear")["status"] == "clear"
    assert protocol.json_button(3, "a", True)["btn_a"] is True


def test_decode_message_handles_json_and_raw():
    assert protocol.decode_message('{"type":"lease","status":"acquired"}') == {
        "type": "lease", "status": "acquired"}
    assert protocol.decode_message(b'{"type":"x"}')["type"] == "x"
    assert protocol.decode_message("not-json")["type"] == "raw"


def test_error_from_message_maps_server_codes():
    assert isinstance(protocol.error_from_message({"type": "error", "code": "CONTROL_BUSY"}), LeaseError)
    assert isinstance(protocol.error_from_message({"type": "error", "code": "CONTROL_STOPPED"}), StoppedError)
    assert isinstance(protocol.error_from_message({"type": "lease", "status": "BUSY"}), LeaseError)
    assert isinstance(protocol.error_from_message({"type": "error", "code": "BOOM"}), TransportError)
    assert protocol.error_from_message({"type": "lease", "status": "acquired"}) is None
    assert protocol.error_from_message({"type": "stop", "status": "stopped"}) is None


def test_send_message_routes_json_and_binary():
    transport = FakeTransport()
    protocol.send_message(transport, {"type": "heartbeat"})
    protocol.send_message(transport, b"abc")
    assert transport.json_messages == [{"type": "heartbeat"}]
    assert transport.binary_messages == [b"abc"]


def test_proto_builders_when_wheel_is_available():
    pytest.importorskip("roboparty.v1.envelope_pb2")
    from roboparty_cli.config import Config

    config = Config()
    envelope = protocol.proto_control(config, 5, axes=protocol.direction_axes("forward"))
    assert envelope.WhichOneof("body") == "control"
    assert envelope.header.sequence == 5
    decoded = protocol.decode_envelope(envelope.SerializeToString())
    assert decoded["type"] == "control"
