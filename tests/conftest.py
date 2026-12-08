"""Shared doubles for unit tests and a local fake robot server for e2e tests."""

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

_WIRE = {}

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


@pytest.fixture(autouse=True)
def _isolated_config_home(tmp_path, monkeypatch):
    """Config.from_args reads ~/.config/roboparty/paired.json; keep tests hermetic.

    Only XDG_CONFIG_HOME is redirected: HOME must stay real so subprocesses keep
    finding user-installed packages (websockets lives in ~/.local).
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))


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
        raw = bytes(raw)
        if not raw:
            # An empty body parses into an empty message, exactly like protobuf.
            return
        key = int(raw.split(b":", 1)[1])
        self.__dict__.update(_WIRE[key].__dict__)


class LeaseResponse(Message):
    # Names copied from the authoritative responses.proto: STATUS_BUSY, not BUSY.
    DESCRIPTOR = MessageDescriptor({
        "status": FieldDescriptor(EnumType({
            1: "STATUS_ACQUIRED",
            2: "STATUS_RELEASED",
            3: "STATUS_HEARTBEAT",
            4: "STATUS_STOPPED",
            5: "STATUS_CLEARED",
            6: "STATUS_BUSY",
            7: "STATUS_ERROR",
        })),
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


class PolicyCommand:
    ACTION_START = 1
    ACTION_STOP = 2


@pytest.fixture
def proto_bindings(monkeypatch):
    """Return ``(commands_pb2, envelope_pb2)`` for the protobuf paths under test.

    The authoritative ``roboparty.v1`` modules win whenever they are installed,
    so every assertion below checks the real schema; the registry-backed doubles
    (``Envelope`` and friends) are installed only when the bindings are missing,
    which keeps the JSON-only coverage job able to reach the protobuf code.
    """
    try:
        from roboparty.v1 import commands_pb2, envelope_pb2
    except ImportError:
        pass
    else:
        return commands_pb2, envelope_pb2

    commands = types.ModuleType("roboparty.v1.commands_pb2")
    for name in ("Axis", "Button", "ButtonState", "PolicyCommand"):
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


def envelope_for(body, envelope_module):
    """Create an envelope of the given module with one response body selected."""
    envelope = envelope_module.Envelope()
    getattr(envelope, body)
    return envelope


# -- e2e harness --------------------------------------------------------


PROXY_ENV = (
    "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
    "ALL_PROXY", "all_proxy",
)
ROBOPARTY_ENV = (
    "RP_SERVICE_TOKEN", "ROBOPARTY_TOKEN", "ROBOPARTY_TLS_PIN",
    "ROBOPARTY_HOST", "ROBOPARTY_PORT", "ROBOPARTY_TRANSPORT",
    "ROBOPARTY_INSECURE_LOCAL", "ROBOPARTY_SAMPLE_DIR", "ROBOPARTY_PAIR_FILE",
)


@pytest.fixture
def robot():
    """Run the shared mock rp_server from the package (same one scripts/dev_run.sh uses)."""
    pytest.importorskip(
        "websockets.sync.server",
        reason="e2e tests require the websockets sync server (websockets >= 11)",
    )
    from roboparty_cli import mock_server

    server, thread, machine = mock_server.serve()
    try:
        yield machine
    finally:
        server.shutdown()
        thread.join(timeout=2)


def run_cli(machine, *args, token="e2e-token", pin="sha256:AA:BB", pair_file=None,
            host="127.0.0.1", transport=None, extra_env=None, timeout=15):
    """Run the installed entry point as a subprocess against the fake robot.

    ``token=None`` omits ``--token`` so the CLI has to log in with a paired app
    key instead; ``pin=None`` omits ``--tls-pin`` so the credential store has to
    supply it; ``pair_file`` points the credential store at a tmp path.
    """
    environment = os.environ.copy()
    for name in PROXY_ENV + ROBOPARTY_ENV:
        environment.pop(name, None)
    environment["PYTHONPATH"] = str(SRC) + os.pathsep + environment.get("PYTHONPATH", "")
    environment["PYTHONUNBUFFERED"] = "1"
    if pair_file is not None:
        environment["ROBOPARTY_PAIR_FILE"] = str(pair_file)
    if extra_env:
        environment.update(extra_env)
    command = [
        sys.executable, "-m", "roboparty_cli.cli",
        "--host", host, "--port", str(machine.port),
        "--insecure-local",
    ]
    if pin is not None:
        command += ["--tls-pin", pin]
    if transport is not None:
        command += ["--transport", transport]
    if token is not None:
        command += ["--token", token]
    command += list(args)
    return subprocess.run(
        command, cwd=str(ROOT), env=environment,
        capture_output=True, text=True, timeout=timeout,
    )


def fetch_pairing_uri(machine):
    """Perform README step 1: ``POST /pair/code`` and return its JSON document."""
    import json
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        "http://127.0.0.1:{}/pair/code".format(machine.port), data=b"", method="POST")
    with opener.open(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))
