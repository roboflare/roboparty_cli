"""Offline mock rp_server (text frames only) for smoke tests and the e2e harness.

The real server multiplexes HTTP and WebSocket on one port, but the ``websockets``
HTTP parser only accepts ``GET``. ``serve()`` therefore binds the public port
itself: ``POST`` requests are answered locally (so ``/pair/code`` and
``/pair/register`` work) and everything else is relayed byte-for-byte to an
internal WebSocket listener.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import socket
import socketserver
import threading
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from websockets.exceptions import ConnectionClosed

from . import pairing

PAIR_CODE = "E2E123"
CHALLENGE_CODE = "challenge-e2e"
AUTH_TOKEN = "e2e-jwt"
PAIR_TTL = 300

# Bodies rp_server only dispatches for the lease holder (ControlLease.dispatch).
GATED_BODIES = ("policy_command", "reset")

HTTP_BODIES = {
    "/health": {"status": "ok", "uptime_s": 12},
    "/api/status": {"state": "idle", "lease": "released"},
    "/sysinfo": {"model": "roboto-origin", "version": "1.0"},
}

REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found"}


class MockRobot:
    """Observable state shared by the mock server and the tests that drive it."""

    def __init__(self):
        self.port = 0
        self.http_requests = []
        self.ws_requests = []
        self.messages = []
        self.telemetry = False
        self.lease_status = "acquired"
        self.stop_status = "stopped"
        self.device_key = ed25519.Ed25519PrivateKey.generate()
        der = self.device_key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.device_spki_b64 = base64.b64encode(der).decode("ascii")
        self.device_spki_sha256 = hashlib.sha256(der).hexdigest()
        self.paired = {}
        self.pair_requests = []
        self.require_auth = False
        self.http_errors = {}
        # Test knob: answer lease.acquire without granting the lease, so the
        # server's LEASE_REQUIRED path can be driven from a black-box test.
        self.reject_lease = False

    def identity(self):
        return {
            "tlsSpkiSha256": "sha256:AA:BB",
            "model": "roboto-origin",
            "features": ["telemetry"],
            "devicePublicKey": self.device_spki_b64,
            "deviceSpkiSha256": self.device_spki_sha256,
        }


def response_for(machine, message):
    """Reply shape for one JSON request frame, or None for fire-and-forget frames."""
    kind = message.get("type")
    if kind == "lease.acquire":
        return {"type": "lease", "status": machine.lease_status, "ttl_ms": 5000}
    if kind == "lease.release":
        return {"type": "lease", "status": "released"}
    if kind == "heartbeat":
        return {"type": "lease", "status": "heartbeat"}
    if kind == "stop":
        return {
            "type": "stop",
            "status": machine.stop_status,
            "request_id": message.get("request_id"),
            "reason": "operator",
        }
    return None


def http_body_for(machine, path):
    if path == "/identity":
        return machine.identity()
    return HTTP_BODIES.get(path)


def pair_code_document(machine):
    """``POST /pair/code``: the signed payload rp_server puts in the QR URI.

    rp_server's PairingManager.generate_code() uses ``time.time() + ttl``, i.e.
    float **seconds**; the URI is signed over the same values.
    """
    expires_at = time.time() + PAIR_TTL
    data = {
        "version": 1,
        "code": PAIR_CODE,
        "expiresAt": expires_at,
        "tlsEnabled": True,
        # The dev mock serves plaintext, but the CLI refuses pairings issued
        # without TLS, mirroring the robot's own payload.
        "tlsSpkiSha256": machine.identity()["tlsSpkiSha256"],
        "deviceSpkiSha256": machine.device_spki_sha256,
        "softwareSn": "mock-sn",
        "serial": "mock-serial",
        "machineId": "mock-machine",
    }
    signature = machine.device_key.sign(pairing.canonical_payload(data).encode("utf-8"))
    data["signature"] = base64.b64encode(signature).decode("ascii")
    blob = json.dumps(data, separators=(",", ":")).encode("utf-8")
    payload = base64.urlsafe_b64encode(blob).decode("ascii").rstrip("=")
    return {
        "code": PAIR_CODE,
        "expiresAt": expires_at,
        "ttl": PAIR_TTL,
        "uri": "{}?data={}".format(pairing.PAIRING_SCHEME, payload),
    }


def decode_client_frame(raw):
    """Decode a text JSON frame or a binary ``Envelope`` into the common dict.

    Returns None for binary frames when roboparty_proto is not installed, which
    keeps the JSON-only dev setup usable.
    """
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        pass
    try:
        from roboparty.v1 import envelope_pb2
    except ImportError:
        return None
    envelope = envelope_pb2.Envelope()
    try:
        envelope.ParseFromString(bytes(raw))
    except Exception:
        return None
    body = envelope.WhichOneof("body")
    if not body:
        return None
    message = {"type": body, "sequence": int(envelope.header.sequence)}
    if body == "control":
        message["axes"] = [{"axis": item.axis, "value": item.value}
                           for item in envelope.control.axes]
        message["buttons"] = [{"button": item.button, "state": item.state, "id": item.id}
                              for item in envelope.control.buttons]
    elif body == "button":
        message.update(button=envelope.button.button, state=envelope.button.state,
                       id=envelope.button.id)
    elif body == "policy_command":
        message.update(name=envelope.policy_command.name,
                       action=envelope.policy_command.action)
    elif body == "reset":
        message.update(token=envelope.reset.token)
    elif body == "stop":
        message.update(status=envelope.stop.status,
                       request_id=envelope.stop.request_id)
    elif body == "lease_command":
        message.update(action=envelope.lease_command.action,
                       request_id=envelope.lease_command.request_id)
    return message


def handle_frame(machine, session_state, message):
    """Reply frames for one client frame, mirroring rp_server's lease rules."""
    kind = message.get("type")
    if kind == "lease.acquire":
        response = response_for(machine, message)
        session_state["leased"] = bool(
            response and response.get("status") == "acquired" and not machine.reject_lease)
        return [response] if response is not None else []
    if kind == "lease.release":
        session_state["leased"] = False
        return [response_for(machine, message)]
    if kind == "policy_command" and message.get("action") == 2:
        # policy ACTION_STOP is short-circuited before the lease check.
        return [{"type": "policy_response", "name": message.get("name"),
                 "state": "STOPPED"}]
    if kind in GATED_BODIES and not session_state["leased"]:
        # ControlLease.dispatch() rejects commands from a session without the
        # lease; STOP is short-circuited before that check.
        return [{"type": "error", "code": "LEASE_REQUIRED",
                 "message": "explicit lease.acquire required"}]
    if kind == "policy_command":
        return [{"type": "policy_response", "name": message.get("name"),
                 "state": "RUNNING"}]
    if kind == "reset":
        return [{"type": "reset_response", "status": "ok"}]
    response = response_for(machine, message)
    return [response] if response is not None else []


def register_document(machine, raw):
    """Return (status, document) for one POST /pair/register body."""
    try:
        document = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return 400, {"error": {"code": "INVALID_PARAMS", "message": "body is not JSON"}}
    if not isinstance(document, dict):
        return 400, {"error": {"code": "INVALID_PARAMS", "message": "body is not an object"}}
    if document.get("code") != PAIR_CODE:
        return 400, {"error": {"code": "PAIR_CODE_INVALID", "message": "unknown pairing code"}}
    public_key_b64 = document.get("appPublicKey")
    try:
        der = base64.b64decode(str(public_key_b64).encode("ascii"), validate=True)
        public_key = serialization.load_der_public_key(der)
    except Exception:
        return 400, {"error": {"code": "INVALID_PUBLIC_KEY", "message": "not a DER SPKI key"}}
    app_key_id = hashlib.sha256(der).hexdigest()[:16]
    replaced = sorted(machine.paired)
    machine.pair_requests.append(dict(document, appKeyId=app_key_id))
    machine.paired[app_key_id] = {
        "public_key": public_key,
        "device_name": document.get("deviceName"),
    }
    return 200, {
        "ok": True,
        "appKeyId": app_key_id,
        "publicKey": public_key_b64,
        "deviceName": document.get("deviceName"),
        "scopes": ["read", "control"],
        "createdAt": int(time.time() * 1000),
        "revoked": False,
        "replaced": replaced,
    }


def verified_challenge(machine, message):
    """Check the P-256 DER signature over ``"<appKeyId>:<challenge>"``."""
    device_id = message.get("device_id")
    entry = machine.paired.get(device_id if isinstance(device_id, str) else "")
    if not entry or entry.get("public_key") is None:
        return False
    try:
        signature = base64.b64decode(str(message.get("signature")).encode("ascii"), validate=True)
        entry["public_key"].verify(
            signature,
            "{}:{}".format(device_id, CHALLENGE_CODE).encode("utf-8"),
            ec.ECDSA(hashes.SHA256()),
        )
    except Exception:
        return False
    return True


def auth_frames(message, machine, authenticated):
    """Return (frames, authenticated) for one handshake frame, or (None, state)."""
    kind = message.get("type")
    if kind == "auth_request":
        return [{"type": "challenge", "challenge_code": CHALLENGE_CODE,
                 "timestamp": int(time.time() * 1000)}], authenticated
    if kind == "challenge_response":
        if not verified_challenge(machine, message):
            return [{"type": "auth_result", "ok": False, "reason": "bad signature"}], False
        return [{
            "type": "auth_result",
            "ok": True,
            "token": AUTH_TOKEN,
            "expires_at": int(time.time() * 1000) + 900000,
            "protocol_version": 2,
            "features": ["telemetry"],
        }], True
    return None, authenticated


def read_request(sock):
    """Read one HTTP request head plus its declared body; None if the peer left."""
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        chunk = sock.recv(4096)
        if not chunk:
            return None, None
        buffer += chunk
    head, _, body = buffer.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip() or 0)
    while len(body) < length:
        chunk = sock.recv(65536)
        if not chunk:
            break
        body += chunk
    return head, body


def pump(source, target):
    """Copy bytes one way, then half-close the destination."""
    try:
        while True:
            chunk = source.recv(65536)
            if not chunk:
                break
            target.sendall(chunk)
    except OSError:  # pragma: no cover - the peer vanished mid-connection
        pass
    finally:
        try:
            target.shutdown(socket.SHUT_WR)
        except OSError:  # pragma: no cover - already closed by the other pump
            pass


class MockServer(socketserver.ThreadingTCPServer):
    """One public port: POST is answered here, everything else is relayed."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, machine, ws_server):
        super().__init__(address, _RelayHandler)
        self.machine = machine
        self.ws_server = ws_server

    def shutdown(self):
        super().shutdown()
        self.ws_server.shutdown()


class _RelayHandler(socketserver.BaseRequestHandler):
    def handle(self):
        server = self.server
        client = self.request
        head, body = read_request(client)
        if head is None:
            return
        if head.startswith(b"POST "):
            self._answer_post(client, head, body)
            return
        target = socket.create_connection(("127.0.0.1", server.ws_server.socket.getsockname()[1]))
        with target:
            target.sendall(head + b"\r\n\r\n" + body)
            upstream = threading.Thread(target=pump, args=(target, client), daemon=True)
            upstream.start()
            pump(client, target)
            upstream.join(timeout=5)

    def _answer_post(self, client, head, body):
        path = head.split(b" ")[1].decode("ascii", "replace").split("?")[0]
        if path == "/pair/register":
            status, document = register_document(self.server.machine, body)
        elif path == "/pair/code":
            # rp_server restricts this to loopback; the mock is loopback-only
            # in practice, so it does not enforce the restriction.
            status, document = 200, pair_code_document(self.server.machine)
        else:
            status, document = 404, {"error": "not found"}
        payload = json.dumps(document).encode("utf-8")
        client.sendall(
            b"HTTP/1.1 %d %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
            b"Connection: close\r\n\r\n" % (status, REASONS.get(status, "Error").encode(),
                                            len(payload))
            + payload
        )


def serve(host="127.0.0.1", port=0):
    """Start the mock robot; returns (server, thread, machine)."""
    from websockets.sync.server import serve as ws_serve

    machine = MockRobot()

    def process_request(connection, request):
        authorization = request.headers.get("Authorization")
        if request.headers.get("Upgrade", "").lower() == "websocket":
            machine.ws_requests.append({"path": request.path, "authorization": authorization})
            return None
        machine.http_requests.append({"path": request.path, "authorization": authorization})
        from websockets.datastructures import Headers
        from websockets.http11 import Response

        document = http_body_for(machine, request.path)
        status = 200 if document is not None else 404
        if request.path in machine.http_errors:
            # Let a test inject a real HTTP failure without stubbing urllib.
            status = machine.http_errors[request.path]
            document = {"error": "injected failure"}
        body = json.dumps(document if document is not None else {"error": "not found"}).encode()
        return Response(
            status,
            {200: "OK", 404: "Not Found"}.get(status, "Error"),
            Headers({"Content-Type": "application/json", "Content-Length": str(len(body))}),
            body,
        )

    def handler(connection):
        def send(frame):
            # The client may close right after its final frame (e.g. the lease
            # release reply); that must not raise inside the mock.
            try:
                connection.send(json.dumps(frame))
            except ConnectionClosed:
                pass

        authenticated = (
            bool(connection.request.headers.get("Authorization")) or not machine.require_auth)
        # Lease ownership is per connection, as it is on rp_server.
        session_state = {"leased": False}
        if machine.telemetry:
            send({
                "type": "battery", "timestamp": 1, "sequence": 1,
                "voltage": 12.0, "current": 0.5, "soc": 80, "temp": 30,
            })
            send({
                "type": "imu", "timestamp": 1, "sequence": 2,
                "quat": [1, 0, 0, 0], "ang_vel": [0, 0, 0],
            })
        for raw in connection:
            message = decode_client_frame(raw)
            if message is None:
                continue
            machine.messages.append(message)
            frames, authenticated = auth_frames(message, machine, authenticated)
            if frames is not None:
                for frame in frames:
                    send(frame)
                continue
            if machine.require_auth and not authenticated:
                send({
                    "type": "error", "code": "UNAUTHORIZED", "message": "authenticate first",
                })
                continue
            for frame in handle_frame(machine, session_state, message):
                send(frame)

    ws_server = ws_serve(handler, host, 0, process_request=process_request)
    ws_thread = threading.Thread(target=ws_server.serve_forever, name="mock-ws", daemon=True)
    ws_thread.start()
    try:
        server = MockServer((host, port), machine, ws_server)
    except OSError:  # pragma: no cover - only when the requested port is taken
        ws_server.shutdown()
        raise
    machine.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, name="mock-robot", daemon=True)
    thread.start()
    return server, thread, machine


def build_parser():
    parser = argparse.ArgumentParser(
        prog="roboparty-mock",
        description="Offline mock rp_server: HTTP discovery, pairing codes and "
                    "text-frame endpoints (/ws-json and /ws) for the JSON lease "
                    "protocol; binary Envelope frames need roboparty_proto.",
    )
    parser.add_argument("--mock", action="store_true",
                        help="accepted for compatibility with the documented dev_run.sh usage")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=9000, help="listen port (default 9000)")
    parser.add_argument("--telemetry", action="store_true", default=True,
                        help="push sample battery/imu frames on connect (default)")
    parser.add_argument("--no-telemetry", dest="telemetry", action="store_false",
                        help="stay silent on connect, so telemetry has nothing to print")
    return parser


def main(argv=None):  # pragma: no cover - blocking console entry point
    args = build_parser().parse_args(argv)
    server, thread, machine = serve(args.host, args.port)
    machine.telemetry = args.telemetry
    print("mock rp_server listening on {}:{} (plain http/ws, JSON transport)".format(
        args.host, machine.port))
    print("try: roboparty --insecure-local --token dev --port {} health".format(machine.port))
    try:
        thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
