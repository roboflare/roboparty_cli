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
from dataclasses import dataclass, replace
from typing import Callable, Optional

from . import app_auth, auth, pairing, protocol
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
    "pair": ["--uri", "--device-name", "--forget"],
    "help": [],
    "clear": [],
    "exit": [],
    "quit": [],
}

# Endpoints the server middleware serves without a Bearer token (ws_server.py).
PUBLIC_PATHS = frozenset({"/health", "/identity"})

BOARD_SCRIPTS = {
    "motors": "motors_py_example.py",
    "imu": "imu_py_example.py",
    "motion": "motion_player.py",
    "set-zero": "set_zero.py",
}

# Board commands that hand the rest of the command line to the upstream script;
# `motion` has its own flags and does not pass anything through.
BOARD_PASSTHROUGH = ("motors", "imu", "set-zero")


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
    parser.add_argument("--pair-file",
                        help="paired app credentials (default ~/.config/roboparty/paired.json)")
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
    for name in BOARD_PASSTHROUGH:
        board_sub.add_parser(name, help="extra arguments are passed to the script")
    motion = board_sub.add_parser("motion", help="play an .npz motion file")
    motion.add_argument("--motion_file", required=True)
    motion.add_argument("--config_file", required=True)
    motion.add_argument("--speed", type=float, default=1.0)
    motion.add_argument("--usd2urdf", action="store_true")

    pair = sub.add_parser("pair", help="register this machine with a robot pairing URI")
    pair.add_argument("--uri", help="roboparty://pair?data=... from the robot's QR code")
    pair.add_argument("--device-name", default="roboparty-cli",
                      help="name shown in the robot's paired-app list (default roboparty-cli)")
    pair.add_argument("--forget", action="store_true",
                      help="delete the stored app key for this host")
    pair.add_argument("--force", action="store_true",
                      help="replace an existing pairing with a new app key")
    return parser


def _split_board_arguments(argv):
    """Split ``board <script> ...`` into the parsed head and the script's own tail.

    argparse's REMAINDER stops at the first option-like token, so ``board imu
    --rate 50`` would be rejected and a ``--`` separator would be handed to the
    script. Splitting before parsing keeps the tail verbatim, in order.
    """
    tokens = list(argv)
    for index in range(len(tokens) - 1):
        if tokens[index] == "board" and tokens[index + 1] in BOARD_PASSTHROUGH:
            tail = tokens[index + 2:]
            return tokens[:index + 2], (tail[1:] if tail[:1] == ["--"] else tail)
    return tokens, None


def parse_command(parser, argv):
    """Parse one command line, keeping the board scripts' opaque arguments."""
    head, extra = _split_board_arguments(argv)
    args = parser.parse_args(head)
    if extra is not None:
        args.extra = extra
    return args


def _http_get(ctx, path):
    context = auth.build_ssl_context(ctx.config)
    auth.verify_identity(ctx.config, context)
    if path not in PUBLIC_PATHS:
        # Prefer a service token, fall back to the paired app key, and only then
        # report that credentials are missing.
        auth.ensure_token(ctx.config)
        ctx.config.require_token()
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
    # Starting a policy dispatches a command, so the server requires the lease.
    # Stopping must never be gated on ownership (same rule as `move stop`).
    session, owned = _ensure_session(ctx, acquire=args.action == "start")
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
    # reset is dispatched as a command, so ControlLease.dispatch demands the lease.
    session, owned = _ensure_session(ctx, acquire=True)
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


def cmd_pair(ctx, args):
    config = ctx.config
    target = "{}:{}".format(config.host, config.port)
    if args.forget:
        if args.uri:
            raise UsageError("--uri and --forget cannot be combined")
        removed = pairing.forget_credentials(config)
        ctx.emit(
            {"removed": removed, "host": config.host, "port": config.port},
            ("forgot pairing for {}".format(target) if removed
             else "no stored pairing for {}".format(target)),
        )
        return 0
    if not args.uri:
        raise UsageError("pairing needs --uri 'roboparty://pair?data=...' (or --forget)")

    payload = pairing.parse_pairing_uri(args.uri)
    pair_config = replace(config, tls_pin=auth.normalise_pin(payload.tls_spki_sha256),
                          identity=None)
    identity = auth.fetch_identity(pair_config)
    pairing.verify_pairing_payload(payload, identity)

    existing = pairing.load_credentials(pair_config).get(pairing.robot_key(pair_config))
    if existing and not args.force:
        raise UsageError(
            "already paired with {}; pass --force to register a new app key".format(target))

    device_name = args.device_name or config.device_id
    app_key = pairing.generate_app_key()
    app_key_id, replaced = pairing.register_app(
        pair_config, payload, app_key.public_key_der_base64, device_name)
    entry = {
        "appKeyId": app_key_id,
        "privateKeyPem": app_key.private_key_pem,
        "publicKeyDerBase64": app_key.public_key_der_base64,
        "deviceName": device_name,
        "tlsPin": pair_config.tls_pin,
        "pairedAt": int(time.time()),
    }
    # Prove the new key works before leaving anything behind on disk. The JWT is
    # deliberately discarded: it must never be printed or persisted.
    _token, expires_at = app_auth.challenge_login(pair_config, entry)
    pairing.save_credentials(pair_config, entry)
    text = "paired with {} as {}".format(target, app_key_id)
    if replaced:
        text += "; robot replaced {}".format(", ".join(str(item) for item in replaced))
    ctx.emit(
        {
            "paired": True,
            "appKeyId": app_key_id,
            "replaced": replaced,
            "host": config.host,
            "port": config.port,
            "expiresAt": expires_at,
        },
        text,
    )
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
    "pair": cmd_pair,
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
        args = parse_command(build_parser(parser_class=_TuiParser), tokens)
    except SystemExit:
        # --help / --version inside the TUI would terminate the interactive loop.
        raise UsageError("command not available in interactive mode: {}".format(tokens[0]))
    if not getattr(args, "command", None):
        raise ValueError("unknown command: {}".format(tokens[0]))
    return dispatch_args(session.config, args, session=session, out=out)
