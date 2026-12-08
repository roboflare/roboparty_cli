"""Shared doubles for unit tests and a local fake robot server for e2e tests."""

import json
import os
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

_WIRE = {}

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class EnumValue:
    def __init__(self, name):
        self.name = name


class EnumType:
    def __init__(self, names):
        self.values_by_number = {
            number: EnumValue(name) for number, name in names.items()
        }


class FieldDescriptor:
    def __init__(self, enum_type=None):
        self.enum_type = enum_type


class MessageDescriptor:
    def __init__(self, fields=None):
        self.fields_by_name = fields or {}


class Repeated:
    def __init__(self):
        self.items = []

    def add(self, **values):
        item = Message(**values)
        self.items.append(item)
        return item

    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        return len(self.items)

    def __getitem__(self, index):
        return self.items[index]


class Message:
    SUBMESSAGES = {
        "header", "control", "button", "lease_command", "stop", "policy_command",
        "query", "reset", "skill_action", "error", "lease_response", "stop_ack",
        "button_ack", "conn", "policy_response", "battery", "imu", "motors",
    }
    REPEATED = {"axes", "buttons", "motors"}

    def __init__(self, **values):
        self.__dict__.update(values)

    def __getattr__(self, name):
        if name in self.REPEATED:
            value = Repeated()
        elif name in self.SUBMESSAGES:
            value = Message()
        else:
            raise AttributeError(name)
        setattr(self, name, value)
        return value

    def SerializeToString(self):
        # Test-only wire format: bytes are handles into a registry of test objects.
        key = len(_WIRE)
        _WIRE[key] = self
        return "fake-proto:{}".format(key).encode()

    def ParseFromString(self, raw):
        key = int(bytes(raw).split(b":", 1)[1])
        self.__dict__.update(_WIRE[key].__dict__)


class LeaseResponse(Message):
    DESCRIPTOR = MessageDescriptor({
        "status": FieldDescriptor(EnumType({1: "ACQUIRED", 2: "BUSY", 3: "STOPPED"})),
    })


class StopAck(Message):
    DESCRIPTOR = MessageDescriptor({
        "state": FieldDescriptor(EnumType({1: "STOPPED", 2: "IDLE"})),
    })


class PolicyResponse(Message):
    DESCRIPTOR = MessageDescriptor({
        "state": FieldDescriptor(EnumType({1: "RUNNING", 2: "STOPPED"})),
    })


class Envelope(Message):
    ONEOFS = {
        "error", "lease_response", "stop_ack", "button_ack", "conn",
        "policy_response", "battery", "imu", "motors", "control", "button",
        "lease_command", "stop", "policy_command", "query", "reset", "skill_action",
    }
    RESPONSES = {
        "lease_response": LeaseResponse,
        "stop_ack": StopAck,
        "policy_response": PolicyResponse,
    }
    DEFAULTS = {
        "error": {"code": "", "message": ""},
        "lease_response": {"status": 0, "request_id": "", "ttl_ms": 0, "message": ""},
        "stop_ack": {"status": "", "request_id": "", "state": 0,
                     "confirmed": False, "reason": ""},
        "button_ack": {"id": 0, "status": ""},
        "conn": {"connected": False, "hardware_ok": False, "protocol_version": 0,
                 "features": []},
        "policy_response": {"name": "", "state": 0, "message": ""},
        "battery": {"voltage": 0.0, "current": 0.0, "soc": 0, "temp": 0.0},
        "imu": {"w": 0.0, "x": 0.0, "y": 0.0, "z": 0.0, "gx": 0.0, "gy": 0.0,
                "gz": 0.0, "ax": 0.0, "ay": 0.0, "az": 0.0, "temperature": 0.0},
    }

    def __getattr__(self, name):
        defaults = self.DEFAULTS.get(name, {})
        if name == "header":
            value = Message(timestamp_ms=0, sequence=0, device_id="")
        elif name in self.RESPONSES:
            value = self.RESPONSES[name](**defaults)
        elif name in self.ONEOFS:
            value = Message(**defaults)
        else:
            raise AttributeError(name)
        setattr(self, name, value)
        if name in self.ONEOFS:
            self._body = name
        return value

    def WhichOneof(self, name):
        assert name == "body"
        return getattr(self, "_body", "")


class Axis:
    AXIS_LX = 1
    AXIS_LY = 2
    AXIS_RX = 3
    AXIS_RY = 4
    AXIS_LT = 5
    AXIS_RT = 6


class Button:
    BUTTON_A = 1
    BUTTON_B = 2
    BUTTON_X = 3
    BUTTON_Y = 4
    BUTTON_LB = 5
    BUTTON_RB = 6
    BUTTON_LTB = 7
    BUTTON_RTB = 8
    BUTTON_LS = 9
    BUTTON_RS = 10
    BUTTON_DU = 11
    BUTTON_DD = 12
    BUTTON_DL = 13
    BUTTON_DR = 14
    BUTTON_START = 15
    BUTTON_SELECT = 16
    BUTTON_MODE = 17


class ButtonState:
    BUTTON_STATE_UP = 0
    BUTTON_STATE_DOWN = 1


class LeaseCommand:
    ACTION_ACQUIRE = 1
    ACTION_RELEASE = 2
    ACTION_HEARTBEAT = 3
    ACTION_STOP = 4
    ACTION_CLEAR_STOP = 5


class PolicyCommand:
    ACTION_START = 1
    ACTION_STOP = 2


class Query:
    WHAT_CONN = 1
    WHAT_SYSINFO = 2
    WHAT_POLICY = 3
    WHAT_ERRORS = 4


@pytest.fixture
def fake_pb2(monkeypatch):
    """Install minimal stand-ins for roboparty.v1's generated protobuf modules."""
    commands = types.ModuleType("roboparty.v1.commands_pb2")
    for name in ("Axis", "Button", "ButtonState", "LeaseCommand", "PolicyCommand", "Query"):
        setattr(commands, name, globals()[name])

    envelope = types.ModuleType("roboparty.v1.envelope_pb2")
    envelope.Envelope = Envelope

    root = types.ModuleType("roboparty")
    package = types.ModuleType("roboparty.v1")
    package.__path__ = []
    package.commands_pb2 = commands
    package.envelope_pb2 = envelope
    root.v1 = package
    for name, module in (
        ("roboparty", root),
        ("roboparty.v1", package),
        ("roboparty.v1.commands_pb2", commands),
        ("roboparty.v1.envelope_pb2", envelope),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    return commands, envelope


def envelope_for(body):
    """Create a fake envelope with one response body selected."""
    envelope = Envelope()
    getattr(envelope, body)
    return envelope


# -- e2e harness --------------------------------------------------------


class FakeRobot:
    def __init__(self):
        self.port = 0
        self.http_requests = []
        self.ws_requests = []
        self.messages = []
        self.telemetry = False
        self.lease_status = "acquired"
        self.stop_status = "stopped"


E2E_IDENTITY = {
    "tlsSpkiSha256": "sha256:AA:BB",
    "model": "roboto-origin",
    "features": ["telemetry"],
}
E2E_HTTP_BODIES = {
    "/identity": E2E_IDENTITY,
    "/health": {"status": "ok", "uptime_s": 12},
    "/api/status": {"state": "idle", "lease": "released"},
    "/sysinfo": {"model": "roboto-origin", "version": "1.0"},
}
PROXY_ENV = (
    "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
    "ALL_PROXY", "all_proxy",
)
ROBOPARTY_ENV = (
    "RP_SERVICE_TOKEN", "ROBOPARTY_TOKEN", "ROBOPARTY_TLS_PIN",
    "ROBOPARTY_HOST", "ROBOPARTY_PORT", "ROBOPARTY_TRANSPORT",
    "ROBOPARTY_INSECURE_LOCAL", "ROBOPARTY_SAMPLE_DIR",
)


@pytest.fixture
def robot():
    pytest.importorskip(
        "websockets.sync.server",
        reason="e2e tests require the websockets sync server (websockets >= 11)",
    )
    from websockets.datastructures import Headers
    from websockets.http11 import Response
    from websockets.sync.server import serve

    machine = FakeRobot()

    def process_request(connection, request):
        authorization = request.headers.get("Authorization")
        if request.headers.get("Upgrade", "").lower() == "websocket":
            machine.ws_requests.append({"path": request.path, "authorization": authorization})
            return None
        machine.http_requests.append({"path": request.path, "authorization": authorization})
        body = json.dumps(E2E_HTTP_BODIES.get(request.path, {"error": "not found"})).encode()
        status = 200 if request.path in E2E_HTTP_BODIES else 404
        return Response(
            status,
            "OK" if status == 200 else "Not Found",
            Headers({"Content-Type": "application/json", "Content-Length": str(len(body))}),
            body,
        )

    def handler(connection):
        if machine.telemetry:
            connection.send(json.dumps({
                "type": "battery", "timestamp": 1, "sequence": 1,
                "voltage": 12.0, "current": 0.5, "soc": 80, "temp": 30,
            }))
            connection.send(json.dumps({
                "type": "imu", "timestamp": 1, "sequence": 2,
                "quat": [1, 0, 0, 0], "ang_vel": [0, 0, 0],
            }))
        for raw in connection:
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            machine.messages.append(message)
            kind = message.get("type")
            response = None
            if kind == "lease.acquire":
                response = {"type": "lease", "status": machine.lease_status, "ttl_ms": 5000}
            elif kind == "lease.release":
                response = {"type": "lease", "status": "released"}
            elif kind == "heartbeat":
                response = {"type": "lease", "status": "heartbeat"}
            elif kind == "stop":
                response = {
                    "type": "stop",
                    "status": machine.stop_status,
                    "request_id": message.get("request_id"),
                    "reason": "operator",
                }
            if response is not None:
                connection.send(json.dumps(response))

    server = serve(handler, "127.0.0.1", 0, process_request=process_request)
    machine.port = server.socket.getsockname()[1]
    thread = threading.Thread(target=server.serve_forever, name="fake-robot", daemon=True)
    thread.start()
    try:
        yield machine
    finally:
        server.shutdown()
        thread.join(timeout=2)


def run_cli(machine, *args, token="e2e-token", pin="sha256:AA:BB", timeout=15):
    """Run the installed entry point as a subprocess against the fake robot."""
    environment = os.environ.copy()
    for name in PROXY_ENV + ROBOPARTY_ENV:
        environment.pop(name, None)
    environment["PYTHONPATH"] = str(SRC) + os.pathsep + environment.get("PYTHONPATH", "")
    environment["PYTHONUNBUFFERED"] = "1"
    command = [
        sys.executable, "-m", "roboparty_cli.cli",
        "--host", "127.0.0.1", "--port", str(machine.port),
        "--insecure-local", "--token", token, "--tls-pin", pin,
        *args,
    ]
    return subprocess.run(
        command, cwd=str(ROOT), env=environment,
        capture_output=True, text=True, timeout=timeout,
    )
