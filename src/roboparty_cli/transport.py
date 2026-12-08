"""Synchronous WebSocket transport for both /ws-json and /ws."""

from __future__ import annotations

import itertools
import json
import threading

from websockets.exceptions import ConnectionClosed

from . import auth, protocol
from .config import PROTO_SUBPROTOCOL
from .errors import CliError, TransportError

try:  # websockets >= 11
    from websockets.sync.client import connect as _ws_connect
    _HEADER_KWARG = "additional_headers"
except ImportError:  # websockets 10.x on Debian packages
    try:
        from websockets.legacy.client import connect as _ws_connect
    except ImportError:  # pragma: no cover - very old versions
        from websockets.client import connect as _ws_connect
    _HEADER_KWARG = "extra_headers"


class Transport:
    """Owns one WebSocket connection and a per-sender sequence counter."""

    def __init__(self, config, verify_identity=True, headers=None):
        self.config = config
        self.verify_identity = verify_identity
        self._headers = headers
        self.ws = None
        self._manager = None
        self._sequence = itertools.count(1)
        self._send_lock = threading.RLock()
        self._closed = False

    def next_sequence(self):
        return next(self._sequence) & 0xFFFFFFFF

    def connect(self):
        if self.ws is not None:
            return self
        ssl_context = auth.build_ssl_context(self.config)
        if self.verify_identity:
            try:
                auth.verify_identity(self.config, ssl_context)
            except CliError:
                raise
        kwargs = {
            # headers={} means an anonymous handshake (the challenge login); None
            # keeps the default Bearer header.
            _HEADER_KWARG: (auth.bearer_headers(self.config) if self._headers is None
                            else dict(self._headers)),
            "ssl": ssl_context,
            "open_timeout": self.config.timeout,
            "close_timeout": 1,
        }
        if self.config.transport == "proto":
            kwargs["subprotocols"] = [PROTO_SUBPROTOCOL]
        try:
            self._manager = _ws_connect(self.config.ws_url, **kwargs)
            self.ws = self._manager.__enter__()
        except CliError:
            # Keep the exit code of the CLI error (e.g. a TLS pin failure is exit 3).
            raise
        except Exception as exc:
            raise TransportError("cannot connect to {}: {}".format(self.config.ws_url, exc))
        return self

    def send_json(self, message):
        payload = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
        self._send(payload)

    def send_bytes(self, payload):
        self._send(payload)

    def _send(self, payload):
        if self.ws is None:
            raise TransportError("transport is not connected")
        with self._send_lock:
            try:
                self.ws.send(payload)
            except ConnectionClosed as exc:
                raise TransportError("connection closed while sending: {}".format(exc))
            except OSError as exc:
                raise TransportError("send failed: {}".format(exc))

    def recv(self, timeout=None):
        if self.ws is None:
            raise TransportError("transport is not connected")
        try:
            try:
                raw = self.ws.recv(timeout=timeout)
            except TypeError:
                raw = self.ws.recv()
        except TimeoutError:
            raise
        except ConnectionClosed as exc:
            raise TransportError("connection closed: {}".format(exc))
        except OSError as exc:
            raise TransportError("receive failed: {}".format(exc))
        return protocol.decode_message(raw)

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
        if self._manager is not None:
            try:
                self._manager.__exit__(None, None, None)
            except Exception:
                pass
        self.ws = None
        self._manager = None

    def __enter__(self):
        return self.connect()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
