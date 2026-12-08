"""Offline mock rp_server (text frames only) for smoke tests and the e2e harness."""

from __future__ import annotations

import argparse
import json
import threading

IDENTITY = {
    "tlsSpkiSha256": "sha256:AA:BB",
    "model": "roboto-origin",
    "features": ["telemetry"],
}

HTTP_BODIES = {
    "/identity": IDENTITY,
    "/health": {"status": "ok", "uptime_s": 12},
    "/api/status": {"state": "idle", "lease": "released"},
    "/sysinfo": {"model": "roboto-origin", "version": "1.0"},
}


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


def serve(host="127.0.0.1", port=0):
    """Start the mock robot; returns (server, thread, machine)."""
    from websockets.datastructures import Headers
    from websockets.http11 import Response
    from websockets.sync.server import serve as ws_serve

    machine = MockRobot()

    def process_request(connection, request):
        authorization = request.headers.get("Authorization")
        if request.headers.get("Upgrade", "").lower() == "websocket":
            machine.ws_requests.append({"path": request.path, "authorization": authorization})
            return None
        machine.http_requests.append({"path": request.path, "authorization": authorization})
        body = json.dumps(HTTP_BODIES.get(request.path, {"error": "not found"})).encode()
        status = 200 if request.path in HTTP_BODIES else 404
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
                # Binary Envelope frames need the real roboparty-proto server.
                continue
            machine.messages.append(message)
            response = response_for(machine, message)
            if response is not None:
                connection.send(json.dumps(response))

    server = ws_serve(handler, host, port, process_request=process_request)
    machine.port = server.socket.getsockname()[1]
    thread = threading.Thread(target=server.serve_forever, name="mock-robot", daemon=True)
    thread.start()
    return server, thread, machine


def build_parser():
    parser = argparse.ArgumentParser(
        prog="roboparty-mock",
        description="Offline mock rp_server: HTTP discovery plus text-frame endpoints "
                    "(/ws-json and /ws) for the JSON lease protocol.",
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
