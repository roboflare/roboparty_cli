"""Command implementations shared by the one-shot CLI and the TUI."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional

from . import auth, protocol
from .config import Config
from .errors import BoardSdkError, LeaseError, TransportError, UsageError
from .session import Session

COMMAND_TREE = {
    "health": [],
    "identity": [],
    "status": [],
    "sysinfo": [],
    "telemetry": ["--duration", "--types"],
    "lease": ["acquire", "release", "status"],
    "move": list(protocol.DIRECTIONS) + ["stop"],
    "button": list(protocol.BUTTON_NAMES),
    "enable": [],
    "policy": ["start", "stop"],
    "estop": [],
    "estop-clear": [],
    "reset": [],
    "board": ["motors", "imu", "motion", "set-zero"],
    "help": [],
    "clear": [],
    "exit": [],
    "quit": [],
}

BOARD_SCRIPTS = {
    "motors": "motors_py_example.py",
    "imu": "imu_py_example.py",
    "motion": "motion_player.py",
    "set-zero": "set_zero.py",
}


def print_stderr(message):
    """Default error sink for commands."""
    print(message, file=sys.stderr)


@dataclass
class CommandContext:
    config: Config
    session: Optional[Session] = None
    out: Callable[[str], None] = print
    err: Callable[[str], None] = print_stderr

    def emit(self, data, text=None):
        if self.config.json_output:
            self.out(json.dumps(data, ensure_ascii=False, default=str))
        elif text is not None:
            self.out(text)
        elif isinstance(data, str):
            self.out(data)
        else:
            self.out(json.dumps(data, ensure_ascii=False, indent=2, default=str))


class _TuiParser(argparse.ArgumentParser):
    """Argument parser that reports errors instead of killing the interactive process."""

    def error(self, message):
        raise UsageError(message)


def build_parser(parser_class=argparse.ArgumentParser):
    from . import __version__

    parser = parser_class(prog="roboparty", description=(
        "Control a RoboParty ROBOTO ORIGIN robot. Run without arguments for the interactive TUI."))
    parser.add_argument("--version", action="version", version="roboparty {}".format(__version__))
    parser.add_argument("--host", help="robot host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, help="rp_server port (default 9000)")
    parser.add_argument("--token", help="Bearer token (or RP_SERVICE_TOKEN)")
    parser.add_argument("--tls-pin", help="expected TLS SPKI SHA-256 pin (or ROBOPARTY_TLS_PIN)")
    parser.add_argument("--ca-cert", help="PEM file used to trust a self-signed robot certificate")
    parser.add_argument("--transport", choices=("json", "proto"), default="json",
                        help="json uses /ws-json; proto uses binary /ws")
    parser.add_argument("--timeout", type=float, default=5.0, help="network timeout in seconds")
    parser.add_argument("--json", dest="json_output", action="store_true", help="machine-readable output")
    parser.add_argument("--insecure-local", action="store_true",
                        help="allow plain ws:// for loopback debugging only")
    parser.add_argument("--device-id", help="device id used in protobuf headers")
    parser.add_argument("--sample-dir", help="directory containing roboparty_example scripts")
    parser.add_argument("-v", "--verbose", action="store_true", help="verbose diagnostics")
    sub = parser.add_subparsers(dest="command")

    for name in ("health", "identity", "status", "sysinfo"):
        sub.add_parser(name)

    telemetry = sub.add_parser("telemetry", help="stream telemetry for a fixed duration")
    telemetry.add_argument("--duration", type=float, default=3.0)
    telemetry.add_argument("--types", default="imu,battery,motors")

    lease = sub.add_parser("lease")
    lease_sub = lease.add_subparsers(dest="action", required=True)
    lease_sub.add_parser("acquire")
    lease_sub.add_parser("release")
    lease_sub.add_parser("status")

    move = sub.add_parser("move")
    move_sub = move.add_subparsers(dest="direction", required=True)
    for direction in protocol.DIRECTIONS + ("stop",):
        direction_parser = move_sub.add_parser(direction)
        direction_parser.add_argument("--duration", type=float, default=1.0)
        direction_parser.add_argument("--speed", type=float, default=1.0)

    button = sub.add_parser("button")
    button.add_argument("name", choices=protocol.BUTTON_NAMES)
    button.add_argument("--hold", type=float, default=0.08)

    sub.add_parser("enable", help="run the X (enable) -> A (reset) -> B (inference) sequence")

    policy = sub.add_parser("policy", help="protobuf-only policy command")
    policy.add_argument("action", choices=("start", "stop"))
    policy.add_argument("--name", required=True, help="policy name")

    sub.add_parser("estop", help="request latched software stop")
    sub.add_parser("estop-clear", help="clear the software stop latch")
    sub.add_parser("reset", help="clear motor errors; requires admin scope")

    board = sub.add_parser("board", help="wrap roboparty_example scripts on the RDK")
    board_sub = board.add_subparsers(dest="board_command", required=True)
    for name in ("motors", "imu", "set-zero"):
        board_sub.add_parser(name).add_argument("extra", nargs=argparse.REMAINDER)
    motion = board_sub.add_parser("motion", help="play an .npz motion file")
    motion.add_argument("--motion_file", required=True)
    motion.add_argument("--config_file", required=True)
    motion.add_argument("--speed", type=float, default=1.0)
    motion.add_argument("--usd2urdf", action="store_true")
    return parser


def _http_get(ctx, path):
    context = auth.build_ssl_context(ctx.config)
    auth.verify_identity(ctx.config, context)
    request = urllib.request.Request(ctx.config.http_base + path, method="GET")
    if ctx.config.token:
        request.headers.update(auth.bearer_headers(ctx.config))
    try:
        with urllib.request.urlopen(request, timeout=ctx.config.timeout, context=context) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise TransportError("GET {} failed with HTTP {}".format(path, exc.code))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise TransportError("GET {} failed: {}".format(path, exc))


def _command_http(ctx, path, label):
    data = _http_get(ctx, path)
    ctx.emit(data, "{}: {}".format(label, json.dumps(data, ensure_ascii=False)))
    return 0


def _telemetry_key(kind, message):
    """Deduplicate frames by sequence when present, otherwise by payload."""
    if message.get("timestamp") is not None or message.get("sequence") is not None:
        return (kind, message.get("timestamp"), message.get("sequence"))
    return (kind, json.dumps(message, sort_keys=True, default=str))


def cmd_telemetry(ctx, args):
    wanted = {item.strip() for item in args.types.split(",") if item.strip()}
    # Reuse the TUI's session: a second WebSocket would fight over the lease and
    # would not see the shared telemetry buffer.
    session, owned = _ensure_session(ctx, acquire=False)
    try:
        try:
            # Servers that only stream to the lease holder would otherwise stay silent.
            session.acquire()
        except LeaseError as exc:
            ctx.err("warning: {}; telemetry may be unavailable".format(exc))
        deadline = time.monotonic() + max(0.1, args.duration)
        seen = set()
        while time.monotonic() < deadline:
            for kind, message in session.telemetry_snapshot().items():
                if wanted and kind not in wanted:
                    continue
                stamp = _telemetry_key(kind, message)
                if stamp in seen:
                    continue
                seen.add(stamp)
                ctx.emit(message)
            time.sleep(0.05)
    finally:
        _release_if_owned(session, owned)
    return 0


def _ensure_session(ctx, acquire=True):
    if ctx.session is not None:
        session = ctx.session
        owned = False
    else:
        session = Session(ctx.config).open(acquire=acquire)
        owned = True
    if acquire and not session.leased:
        session.acquire()
    return session, owned


def _release_if_owned(session, owned):
    if owned:
        session.close()


def cmd_lease(ctx, args):
    if args.action == "status":
        if ctx.session is None:
            ctx.emit({"status": "unknown", "detail": "one-shot commands do not persist a lease"})
        else:
            ctx.emit({
                "status": "acquired" if ctx.session.leased else "released",
                "stop_latched": ctx.session.stop_latched,
            })
        return 0
    if ctx.session is not None:
        session = ctx.session
        owned = False
    else:
        session = Session(ctx.config).open()
        owned = True
    try:
        if args.action == "acquire":
            session.acquire()
        else:
            session.release()
        ctx.emit({"status": "acquired" if session.leased else "released"})
        return 0
    finally:
        if owned and args.action == "acquire":
            # A standalone acquire cannot keep a lease after its process exits.
            session.close()


def cmd_move(ctx, args):
    if args.direction == "stop":
        # Stopping must never be gated on ownership: another controller may hold the lease.
        if ctx.session is None:
            with Session(ctx.config) as session:
                session.send_control("stop")
                ctx.emit({"status": "stopped", "leased": session.leased})
        else:
            ctx.session.stop_jog()
            ctx.session.send_control("stop")
            ctx.emit({"status": "stopped", "leased": ctx.session.leased})
        return 0
    session, owned = _ensure_session(ctx)
    try:
        session.move(args.direction, args.duration, args.speed)
        ctx.emit({"status": "moved", "direction": args.direction, "duration": args.duration})
    finally:
        _release_if_owned(session, owned)
    return 0


def cmd_button(ctx, args):
    session, owned = _ensure_session(ctx)
    try:
        session.press_button(args.name, args.hold)
        ctx.emit({"status": "pressed", "button": args.name})
    finally:
        _release_if_owned(session, owned)
    return 0


def cmd_enable(ctx, args):
    session, owned = _ensure_session(ctx)
    try:
        for name in ("x", "a", "b"):
            session.press_button(name, 0.1)
            time.sleep(0.15)
        ctx.emit({"status": "enabled", "sequence": ["x", "a", "b"]})
    finally:
        _release_if_owned(session, owned)
    return 0


def cmd_policy(ctx, args):
    session, owned = _ensure_session(ctx, acquire=False)
    try:
        result = session.policy(args.name, args.action)
        ctx.emit(result)
    finally:
        _release_if_owned(session, owned)
    return 0


def cmd_estop(ctx, args):
    session, owned = _ensure_session(ctx, acquire=False)
    try:
        result = session.stop(clear=False)
        ctx.emit(result)
    finally:
        _release_if_owned(session, owned)
    return 0


def cmd_estop_clear(ctx, args):
    session, owned = _ensure_session(ctx, acquire=False)
    try:
        result = session.clear_stop()
        if ctx.session is not None:
            session.acquire()
        ctx.emit(result)
    finally:
        _release_if_owned(session, owned)
    return 0


def cmd_reset(ctx, args):
    session, owned = _ensure_session(ctx, acquire=False)
    try:
        ctx.emit(session.reset())
    finally:
        _release_if_owned(session, owned)
    return 0


def cmd_board(ctx, args):
    script = BOARD_SCRIPTS.get(args.board_command)
    if script is None:
        raise BoardSdkError("unknown board command: {}".format(args.board_command))
    path = os.path.join(ctx.config.sample_dir, script)
    if not os.path.isfile(path):
        raise BoardSdkError(
            "{} not found; install roboparty_example under {} or set --sample-dir".format(
                script, ctx.config.sample_dir))
    extra = list(getattr(args, "extra", []) or [])
    if args.board_command == "motion":
        extra = [
            "--motion_file", args.motion_file,
            "--config_file", args.config_file,
            "--speed", str(args.speed),
        ]
        if args.usd2urdf:
            extra.append("--usd2urdf")
    command = [sys.executable, path] + extra
    ctx.emit({"status": "running", "command": command}, "running {}".format(" ".join(command)))
    completed = subprocess.run(command, check=False)
    if completed.returncode:
        raise BoardSdkError("{} exited with code {}".format(script, completed.returncode))
    return 0


HANDLERS = {
    "health": lambda ctx, args: _command_http(ctx, "/health", "health"),
    "identity": lambda ctx, args: _command_http(ctx, "/identity", "identity"),
    "status": lambda ctx, args: _command_http(ctx, "/api/status", "status"),
    "sysinfo": lambda ctx, args: _command_http(ctx, "/sysinfo", "sysinfo"),
    "telemetry": cmd_telemetry,
    "lease": cmd_lease,
    "move": cmd_move,
    "button": cmd_button,
    "enable": cmd_enable,
    "policy": cmd_policy,
    "estop": cmd_estop,
    "estop-clear": cmd_estop_clear,
    "reset": cmd_reset,
    "board": cmd_board,
}


def dispatch_args(config, args, session=None, out=print, err=None):
    """Dispatch a parsed argument namespace using a shared or fresh session."""
    ctx = CommandContext(config, session=session, out=out, err=err or print_stderr)
    handler = HANDLERS.get(args.command)
    if handler is None:
        raise ValueError("unsupported command: {}".format(args.command))
    return handler(ctx, args)


def dispatch_text(session, text, out=None):
    """Dispatch one command line from the interactive TUI."""
    out = out or getattr(session, "output", print)
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise ValueError("invalid command: {}".format(exc))
    if not tokens:
        return 0
    if tokens[0] in ("help", "?"):
        out("commands: " + ", ".join(sorted(COMMAND_TREE)))
        return 0
    if tokens[0] in ("clear", "exit", "quit"):
        return 0
    try:
        args = build_parser(parser_class=_TuiParser).parse_args(tokens)
    except SystemExit:
        # --help / --version inside the TUI would terminate the interactive loop.
        raise UsageError("command not available in interactive mode: {}".format(tokens[0]))
    if not getattr(args, "command", None):
        raise ValueError("unknown command: {}".format(tokens[0]))
    return dispatch_args(session.config, args, session=session, out=out)
