"""Message builders and decoders for the roboparty.v1 JSON and protobuf paths."""

from __future__ import annotations

import json
import secrets
import time

from .errors import LeaseError, ProtoDependencyError, StoppedError, server_error

BUTTON_NAMES = (
    "a", "b", "x", "y", "lb", "rb", "ltb", "rtb", "ls", "rs",
    "du", "dd", "dl", "dr", "start", "select", "mode",
)
DIRECTIONS = ("forward", "back", "left", "right")

_AXIS_JSON = {
    "left_stick_x": "AXIS_LX",
    "left_stick_y": "AXIS_LY",
    "right_stick_x": "AXIS_RX",
    "right_stick_y": "AXIS_RY",
    "lt": "AXIS_LT",
    "rt": "AXIS_RT",
}
_BUTTON_ENUM = {
    "a": "BUTTON_A", "b": "BUTTON_B", "x": "BUTTON_X", "y": "BUTTON_Y",
    "lb": "BUTTON_LB", "rb": "BUTTON_RB", "ltb": "BUTTON_LTB", "rtb": "BUTTON_RTB",
    "ls": "BUTTON_LS", "rs": "BUTTON_RS", "du": "BUTTON_DU", "dd": "BUTTON_DD",
    "dl": "BUTTON_DL", "dr": "BUTTON_DR", "start": "BUTTON_START",
    "select": "BUTTON_SELECT", "mode": "BUTTON_MODE",
}
# json_gateway._BUTTONS only maps these twelve keys; anything else is dropped
# by the gateway without an error, so the CLI refuses them up front.
_JSON_BUTTON_KEY = {
    "a": "btn_a", "b": "btn_b", "x": "btn_x", "y": "btn_y",
    "lb": "btn_lb", "rb": "btn_rb", "ltb": "btn_lt", "rtb": "btn_rt",
    "du": "dpad_up", "dd": "dpad_down", "dl": "dpad_left", "dr": "dpad_right",
}
JSON_BUTTON_NAMES = tuple(name for name in BUTTON_NAMES if name in _JSON_BUTTON_KEY)


def require_json_button(name):
    """Raise unless the JSON gateway knows this button name."""
    if name not in _JSON_BUTTON_KEY:
        raise ProtoDependencyError(
            "button {!r} is only available with --transport proto "
            "(the JSON gateway supports: {})".format(name, ", ".join(JSON_BUTTON_NAMES)))
    return name


def normalise_status(value):
    """Map `STATUS_ACQUIRED` and `acquired` onto the same lowercase token."""
    text = str(value or "").strip().upper()
    if text.startswith("STATUS_"):
        text = text[len("STATUS_"):]
    return text.lower()


def now_ms():
    return int(time.time() * 1000)


def clamp(value, low=-1.0, high=1.0):
    value = float(value)
    if value != value:  # NaN
        return 0.0
    return max(low, min(high, value))


def direction_axes(direction, speed=1.0):
    """Map a movement direction to right-stick axes used by the inference node."""
    value = clamp(speed)
    axes = {"right_stick_x": 0.0, "right_stick_y": 0.0}
    if direction == "forward":
        axes["right_stick_y"] = -value
    elif direction == "back":
        axes["right_stick_y"] = value
    elif direction == "left":
        axes["right_stick_x"] = -value
    elif direction == "right":
        axes["right_stick_x"] = value
    elif direction != "stop":
        raise ValueError("unknown direction: {}".format(direction))
    return axes


def json_control(sequence, axes=None, buttons=None, timestamp=None):
    """Build the /ws-json control packet shape used by json_gateway.py."""
    message = {
        "type": "control",
        "timestamp": timestamp or now_ms(),
        "sequence": int(sequence),
    }
    for key, value in (axes or {}).items():
        if key in _AXIS_JSON:
            message[key] = clamp(value)
    for name, pressed in (buttons or {}).items():
        key = _JSON_BUTTON_KEY.get(name)
        if key:
            message[key] = bool(pressed)
    return message


def json_button(sequence, name, pressed, timestamp=None):
    return json_control(sequence, buttons={name: pressed}, timestamp=timestamp)


def json_lease(action):
    if action not in ("acquire", "release"):
        raise ValueError("lease action must be acquire or release")
    return {"type": "lease.{}".format(action)}


def json_heartbeat():
    return {"type": "heartbeat"}


def json_stop(status, request_id=None):
    if status not in ("request", "clear"):
        raise ValueError("stop status must be request or clear")
    message = {"type": "stop", "status": status}
    if request_id:
        message["request_id"] = request_id
    return message


def json_auth_request(device_id):
    """First frame of the /ws-json challenge-response handshake."""
    return {"type": "auth_request", "device_id": device_id}


def json_challenge_response(device_id, signature):
    """Answer a challenge with the base64 DER signature over "<appKeyId>:<code>"."""
    return {"type": "challenge_response", "device_id": device_id, "signature": signature}


def _pb2():
    try:
        from roboparty.v1 import commands_pb2, envelope_pb2
    except ImportError as exc:
        raise ProtoDependencyError(
            "protobuf mode needs the roboparty_proto bindings plus a protobuf "
            "runtime >= 4.21. The Debian package ships the bindings; install "
            "python3-protobuf (>= 4.21) there. Everywhere else install the "
            "roboparty_proto-*.whl attached to the roboparty-cli release (or "
            "build it with roboparty_rp_server's build_proto_wheel.py) and use "
            "the '.[proto]' extra."
        ) from exc
    return commands_pb2, envelope_pb2


def _new_envelope(config, sequence):
    _, envelope_pb2 = _pb2()
    env = envelope_pb2.Envelope()
    env.header.timestamp_ms = now_ms()
    env.header.sequence = int(sequence)
    env.header.device_id = config.device_id
    return env


def proto_control(config, sequence, axes=None, buttons=None):
    commands_pb2, _ = _pb2()
    env = _new_envelope(config, sequence)
    frame = env.control
    for key, value in (axes or {}).items():
        enum_name = _AXIS_JSON.get(key)
        if enum_name:
            frame.axes.add(axis=getattr(commands_pb2.Axis, enum_name), value=clamp(value))
    for name, pressed in (buttons or {}).items():
        enum_name = _BUTTON_ENUM.get(name)
        if enum_name:
            frame.buttons.add(
                button=getattr(commands_pb2.Button, enum_name),
                state=(commands_pb2.ButtonState.BUTTON_STATE_DOWN if pressed
                       else commands_pb2.ButtonState.BUTTON_STATE_UP),
                id=int(sequence),
            )
    return env


def proto_button(config, sequence, name, pressed):
    commands_pb2, _ = _pb2()
    enum_name = _BUTTON_ENUM.get(name)
    if not enum_name:
        raise ValueError("unknown button: {}".format(name))
    env = _new_envelope(config, sequence)
    env.button.button = getattr(commands_pb2.Button, enum_name)
    env.button.state = (commands_pb2.ButtonState.BUTTON_STATE_DOWN if pressed
                        else commands_pb2.ButtonState.BUTTON_STATE_UP)
    env.button.id = int(sequence)
    return env


def proto_stop(config, sequence, status, request_id=None):
    env = _new_envelope(config, sequence)
    env.stop.status = status
    env.stop.request_id = request_id or secrets.token_hex(8)
    return env


def proto_policy(config, sequence, name, action):
    commands_pb2, _ = _pb2()
    env = _new_envelope(config, sequence)
    env.policy_command.name = name
    env.policy_command.action = (
        commands_pb2.PolicyCommand.ACTION_START if action == "start"
        else commands_pb2.PolicyCommand.ACTION_STOP
    )
    return env


def proto_reset(config, sequence, token=""):
    env = _new_envelope(config, sequence)
    env.reset.token = token
    return env


def _enum_name(message, field):
    try:
        descriptor = message.DESCRIPTOR.fields_by_name[field]
        value = getattr(message, field)
        if descriptor.enum_type is not None:
            return descriptor.enum_type.values_by_number[value].name
    except (KeyError, AttributeError, IndexError):
        pass
    return str(getattr(message, field, ""))


def decode_envelope(raw):
    """Decode a protobuf Envelope into the common message dictionary."""
    _, envelope_pb2 = _pb2()
    env = envelope_pb2.Envelope()
    env.ParseFromString(raw)
    body = env.WhichOneof("body")
    if not body:
        return {"type": "empty"}
    stamp = env.header.timestamp_ms or now_ms()
    result = {"type": body, "timestamp": stamp, "sequence": env.header.sequence}
    if body == "error":
        result.update(code=env.error.code, message=env.error.message)
    elif body == "lease_response":
        result.update(
            status=_enum_name(env.lease_response, "status"),
            request_id=env.lease_response.request_id,
            ttl_ms=env.lease_response.ttl_ms,
            message=env.lease_response.message,
        )
    elif body == "stop_ack":
        result.update(
            status=env.stop_ack.status,
            request_id=env.stop_ack.request_id,
            state=_enum_name(env.stop_ack, "state"),
            confirmed=env.stop_ack.confirmed,
            reason=env.stop_ack.reason,
        )
    elif body == "button_ack":
        # ResponseStatus is an enum on the wire; expose its descriptor name.
        result.update(id=env.button_ack.id, status=_enum_name(env.button_ack, "status"))
    elif body == "conn":
        result.update(
            connected=env.conn.connected,
            hardware_ok=env.conn.hardware_ok,
            protocol_version=env.conn.protocol_version,
            features=list(env.conn.features),
        )
    elif body == "policy_response":
        result.update(
            name=env.policy_response.name,
            state=_enum_name(env.policy_response, "state"),
            message=env.policy_response.message,
        )
    elif body == "battery":
        result.update(
            voltage=env.battery.voltage, current=env.battery.current,
            soc=env.battery.soc, temp=env.battery.temp,
        )
    elif body == "imu":
        result.update(
            quat=[env.imu.w, env.imu.x, env.imu.y, env.imu.z],
            ang_vel=[env.imu.gx, env.imu.gy, env.imu.gz],
            lin_acc=[env.imu.ax, env.imu.ay, env.imu.az],
            temp=env.imu.temperature,
        )
    elif body == "motors":
        motors = list(env.motors.motors)
        result.update(
            id=[m.id for m in motors],
            position=[m.position for m in motors],
            speed=[m.speed for m in motors],
            temperature=[m.temperature for m in motors],
            error=[m.error for m in motors],
        )
    return result


def decode_message(raw):
    """Normalise a text JSON frame or a binary Envelope frame to a dict."""
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
        try:
            value = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return decode_envelope(data)
        return value if isinstance(value, dict) else {"type": "raw", "data": value}
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError:
            return {"type": "raw", "data": raw}
        return value if isinstance(value, dict) else {"type": "raw", "data": value}
    return raw if isinstance(raw, dict) else {"type": "raw", "data": raw}


def send_message(transport, message):
    """Send a dict as JSON or a protobuf Envelope/bytes as a binary frame."""
    if isinstance(message, dict):
        transport.send_json(message)
    elif isinstance(message, bytes):
        transport.send_bytes(message)
    elif hasattr(message, "SerializeToString"):
        transport.send_bytes(message.SerializeToString())
    else:
        raise TypeError("unsupported message type: {}".format(type(message)))


def error_from_message(message):
    """Return a CLI error if a server message reports failure, else None."""
    if not isinstance(message, dict):
        return None
    if message.get("type") == "error":
        return server_error(message.get("code"), message.get("message", "server error"))
    if message.get("type") in ("lease", "lease_response"):
        # responses.proto spells these STATUS_BUSY / STATUS_STOPPED; the JSON
        # gateway spells them busy / stopped.
        status = normalise_status(message.get("status"))
        if status in ("busy", "control_busy"):
            return LeaseError("CONTROL_BUSY: another controller owns the robot")
        if status in ("stopped", "control_stopped"):
            return StoppedError(
                "CONTROL_STOPPED: run 'roboparty estop-clear' before acquiring control")
    return None
