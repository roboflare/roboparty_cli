import importlib
import itertools
import json
import sys
import types

import pytest
from websockets.exceptions import ConnectionClosed

from roboparty_cli import transport as transport_module
from roboparty_cli.config import Config
from roboparty_cli.errors import AuthError, TransportError
from roboparty_cli.transport import Transport


def closed_error():
    return ConnectionClosed(None, None)


class FakeSocket:
    def __init__(self, send_error=None, close_error=None):
        self.sent = []
        self.incoming = []
        self.send_error = send_error
        self.recv_error = None
        self.timeout_keyword = True
        self.close_error = close_error
        self.closed = False

    def send(self, payload):
        if self.send_error:
            raise self.send_error
        self.sent.append(payload)

    def recv(self, timeout=None):
        if self.recv_error:
            raise self.recv_error
        if not self.timeout_keyword and timeout is not None:
            raise TypeError("unexpected keyword argument")
        if not self.incoming:
            raise TimeoutError
        return self.incoming.pop(0)

    def close(self):
        self.closed = True
        if self.close_error:
            raise self.close_error


class FakeManager:
    def __init__(self, socket, enter_error=None, exit_error=None):
        self.socket = socket
        self.enter_error = enter_error
        self.exit_error = exit_error
        self.entered = False
        self.exited = False

    def __enter__(self):
        if self.enter_error:
            raise self.enter_error
        self.entered = True
        return self.socket

    def __exit__(self, *args):
        self.exited = True
        if self.exit_error:
            raise self.exit_error


def local_config(**kwargs):
    return Config(host="127.0.0.1", insecure_local=True, token="token", **kwargs)


def patch_connect(monkeypatch, manager, captured=None, error=None):
    def connect(url, **kwargs):
        if captured is not None:
            captured.update(url=url, kwargs=kwargs)
        if error:
            raise error
        return manager

    monkeypatch.setattr(transport_module, "_ws_connect", connect)


def test_transport_import_fallbacks(monkeypatch):
    legacy = types.ModuleType("websockets.legacy.client")
    legacy.connect = lambda *args, **kwargs: None
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "websockets.sync.client", None)
        patch.setitem(sys.modules, "websockets.legacy.client", legacy)
        importlib.reload(transport_module)
        assert transport_module._HEADER_KWARG == "extra_headers"

    old = types.ModuleType("websockets.client")
    old.connect = lambda *args, **kwargs: None
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "websockets.sync.client", None)
        patch.setitem(sys.modules, "websockets.legacy.client", None)
        patch.setitem(sys.modules, "websockets.client", old)
        importlib.reload(transport_module)
        assert transport_module._HEADER_KWARG == "extra_headers"
    importlib.reload(transport_module)


def test_connect_uses_headers_subprotocol_and_reuses_socket(monkeypatch):
    socket, manager = FakeSocket(), None
    manager = FakeManager(socket)
    captured = {}
    patch_connect(monkeypatch, manager, captured)
    verified = []
    monkeypatch.setattr(transport_module.auth, "verify_identity", lambda config, context: verified.append(config))

    client = Transport(local_config(transport="proto"))
    assert client.connect() is client
    assert client.connect() is client
    assert manager.entered and len(verified) == 1
    assert captured["url"] == "ws://127.0.0.1:9000/ws"
    assert captured["kwargs"]["additional_headers"] == {"Authorization": "Bearer token"}
    assert captured["kwargs"]["subprotocols"] == ["roboparty.v2.proto"]
    assert client.next_sequence() == 1
    client._sequence = itertools.count(0xFFFFFFFF)
    assert client.next_sequence() == 0xFFFFFFFF
    assert client.next_sequence() == 0
    client.close()


def test_connect_honours_an_explicit_header_override(monkeypatch):
    """headers={} is the anonymous handshake the challenge login needs."""
    captured = {}
    patch_connect(monkeypatch, FakeManager(FakeSocket()), captured)
    monkeypatch.setattr(transport_module.auth, "verify_identity", lambda *args: None)

    anonymous = Transport(local_config(), headers={})
    anonymous.connect()
    assert captured["kwargs"]["additional_headers"] == {}
    anonymous.close()

    extra = Transport(local_config(), headers={"X-Trace": "1"})
    extra.connect()
    assert captured["kwargs"]["additional_headers"] == {"X-Trace": "1"}
    extra.close()


def test_connect_propagates_identity_errors_and_wraps_failures(monkeypatch):
    manager = FakeManager(FakeSocket())

    def reject(config, context):
        raise AuthError("bad pin")

    monkeypatch.setattr(transport_module.auth, "verify_identity", reject)
    patch_connect(monkeypatch, manager)
    with pytest.raises(AuthError):
        Transport(local_config()).connect()

    monkeypatch.setattr(transport_module.auth, "verify_identity", lambda *args: None)
    patch_connect(monkeypatch, manager, error=RuntimeError("offline"))
    with pytest.raises(TransportError, match="cannot connect"):
        Transport(local_config()).connect()

    patch_connect(monkeypatch, manager, error=AuthError("TLS pin mismatch"))
    with pytest.raises(AuthError, match="TLS pin mismatch"):
        Transport(local_config()).connect()

    called = []
    monkeypatch.setattr(transport_module.auth, "verify_identity",
                        lambda *args: called.append(True))
    patch_connect(monkeypatch, manager)
    client = Transport(local_config(), verify_identity=False)
    with client:
        assert called == []
    assert manager.exited


def test_send_rejects_disconnected_and_wraps_socket_errors(monkeypatch):
    client = Transport(local_config())
    with pytest.raises(TransportError, match="not connected"):
        client.send_json({"type": "heartbeat"})
    with pytest.raises(TransportError, match="not connected"):
        client.send_bytes(b"raw")
    with pytest.raises(TransportError, match="not connected"):
        client.recv()

    socket = FakeSocket(send_error=closed_error())
    patch_connect(monkeypatch, FakeManager(socket))
    monkeypatch.setattr(transport_module.auth, "verify_identity", lambda *args: None)
    client.connect()
    with pytest.raises(TransportError, match="connection closed while sending"):
        client.send_json({"type": "heartbeat"})
    socket.send_error = OSError("broken pipe")
    with pytest.raises(TransportError, match="send failed"):
        client.send_bytes(b"raw")
    client.close()


def test_recv_decodes_frames_and_wraps_socket_errors(monkeypatch):
    socket = FakeSocket()
    socket.incoming = ['{"type":"lease","status":"acquired"}']
    patch_connect(monkeypatch, FakeManager(socket))
    monkeypatch.setattr(transport_module.auth, "verify_identity", lambda *args: None)
    client = Transport(local_config()).connect()
    assert client.recv(timeout=1)["status"] == "acquired"

    socket.timeout_keyword = False
    socket.incoming = ['{"type":"heartbeat"}']
    assert client.recv(timeout=0.1)["type"] == "heartbeat"

    with pytest.raises(TimeoutError):
        client.recv()
    socket.recv_error = closed_error()
    with pytest.raises(TransportError, match="connection closed"):
        client.recv()
    socket.recv_error = OSError("read failed")
    with pytest.raises(TransportError, match="receive failed"):
        client.recv()
    client.close()


def test_close_without_connection_or_manager():
    Transport(local_config()).close()
    client = Transport(local_config())
    client.ws = FakeSocket()
    client.close()
    assert client.ws is None


def test_close_swallows_errors_and_is_idempotent(monkeypatch):
    socket = FakeSocket(close_error=RuntimeError("close failed"))
    manager = FakeManager(socket, exit_error=RuntimeError("exit failed"))
    patch_connect(monkeypatch, manager)
    monkeypatch.setattr(transport_module.auth, "verify_identity", lambda *args: None)
    client = Transport(local_config()).connect()
    client.send_json({"type": "heartbeat"})
    assert json.loads(socket.sent[0]) == {"type": "heartbeat"}
    client.close()
    assert manager.exited and socket.closed
    assert client.ws is None and client._manager is None
    client.close()
