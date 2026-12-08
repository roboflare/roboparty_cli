import json
import runpy
import ssl
import sys
import urllib.error
from argparse import Namespace

import pytest

from roboparty_cli import auth, cli, commands, pairing
from roboparty_cli import tui as tui_module
from roboparty_cli.config import Config
from roboparty_cli.errors import AuthError, TransportError, UsageError


class Response:
    def __init__(self, payload):
        if isinstance(payload, bytes):
            self.body = payload
        else:
            self.body = json.dumps(payload).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_build_parser_parses_all_command_groups():
    parser = commands.build_parser()
    args = parser.parse_args(["--transport", "proto", "move", "forward", "--duration", "2"])
    assert args.transport == "proto"
    assert args.command == "move"
    assert args.direction == "forward"
    assert args.duration == 2
    assert parser.parse_args(["button", "x"]).name == "x"
    assert parser.parse_args(["lease", "status"]).action == "status"


def test_config_env_fallback_and_insecure_local_scope(monkeypatch):
    monkeypatch.setenv("RP_SERVICE_TOKEN", "env-token")
    monkeypatch.setenv("ROBOPARTY_TLS_PIN", "SHA256:AA:BB")
    config = Config.from_args(Namespace(
        host=None, port=None, token=None, tls_pin=None, ca_cert=None, transport=None,
        timeout=None, json_output=False, verbose=False, insecure_local=False,
        device_id=None, sample_dir=None,
    ))
    assert config.token == "env-token"
    assert config.tls_pin == "SHA256:AA:BB"
    assert config.ws_url == "wss://127.0.0.1:9000/ws-json"
    config.host = "example.com"
    config.insecure_local = True
    with pytest.raises(UsageError):
        _ = config.scheme


def test_config_falls_back_to_the_stored_tls_pin(tmp_path):
    """Pairing pinned the identity on disk; a remote host must not need --tls-pin."""
    pair_file = tmp_path / "paired.json"
    args = Namespace(
        host="192.0.2.10", port=9443, token=None, tls_pin=None, ca_cert=None,
        transport=None, timeout=None, json_output=False, verbose=False,
        insecure_local=False, device_id=None, sample_dir=None,
        pair_file=str(pair_file),
    )
    assert Config.from_args(args).tls_pin is None

    stored = Config(host="192.0.2.10", port=9443, pair_file=str(pair_file))
    pairing.save_credentials(stored, {"appKeyId": "abc"})
    assert Config.from_args(args).tls_pin is None

    pairing.save_credentials(stored, {"appKeyId": "abc", "tlsPin": "SHA256:AA:BB"})
    assert Config.from_args(args).tls_pin == "aabb"

    # An explicit pin always wins over the stored one.
    args.tls_pin = "SHA256:CC:DD"
    assert Config.from_args(args).tls_pin == "SHA256:CC:DD"

    # A damaged store behaves like "no stored pin" for public commands.
    args.tls_pin = None
    pair_file.write_text("{broken", encoding="utf-8")
    assert Config.from_args(args).tls_pin is None


def test_pair_parser_wires_pair_file_and_subcommand_options(monkeypatch):
    parser = commands.build_parser()
    args = parser.parse_args([
        "--pair-file", "/tmp/cli.json", "pair",
        "--uri", "roboparty://pair?data=x", "--device-name", "station", "--force",
    ])
    assert args.command == "pair"
    assert args.pair_file == "/tmp/cli.json"
    assert args.uri == "roboparty://pair?data=x"
    assert args.device_name == "station"
    assert args.force is True
    assert args.forget is False
    assert Config.from_args(args).pair_file == "/tmp/cli.json"

    # Without --pair-file the environment supplies the path.
    monkeypatch.setenv("ROBOPARTY_PAIR_FILE", "/tmp/env.json")
    assert Config.from_args(parser.parse_args(["pair", "--forget"])).pair_file == "/tmp/env.json"
    assert Config.from_args(parser.parse_args(["health"])).pair_file == "/tmp/env.json"
    monkeypatch.delenv("ROBOPARTY_PAIR_FILE")
    assert Config.from_args(parser.parse_args(["health"])).pair_file is None


def test_config_rejects_bad_values_and_exposes_headers(monkeypatch):
    args = Namespace(
        host=None, port=None, token=None, tls_pin=None, ca_cert=None, transport=None,
        timeout=None, json_output=False, verbose=False, insecure_local=False,
        device_id=None, sample_dir=None,
    )
    with pytest.raises(UsageError, match="invalid port"):
        Config.from_args(Namespace(**{**vars(args), "port": "abc"}))
    with pytest.raises(UsageError, match="between 1 and 65535"):
        Config.from_args(Namespace(**{**vars(args), "port": 70000}))
    with pytest.raises(UsageError, match="transport"):
        Config.from_args(Namespace(**{**vars(args), "transport": "udp"}))

    monkeypatch.setenv("ROBOPARTY_INSECURE_LOCAL", "YES")
    assert Config.from_args(args).insecure_local is True
    monkeypatch.delenv("ROBOPARTY_INSECURE_LOCAL")
    monkeypatch.setenv("ROBOPARTY_HOST", "localhost")
    monkeypatch.setenv("ROBOPARTY_PORT", "8123")
    monkeypatch.setenv("ROBOPARTY_TOKEN", "fallback-token")
    from_args = Config.from_args(args)
    assert from_args.host == "localhost" and from_args.port == 8123
    assert from_args.token == "fallback-token"
    assert Config(token="abc").headers() == {"Authorization": "Bearer abc"}
    with pytest.raises(UsageError, match="Bearer token required"):
        Config().require_token()


def test_normalise_pin_and_ssl_context(monkeypatch):
    assert auth.normalise_pin(None) == ""
    assert auth.normalise_pin(" SHA256:aa:bb ") == "aabb"
    assert auth.build_ssl_context(Config(insecure_local=True)) is None

    created = {}

    def create_default_context(cafile=None):
        created["cafile"] = cafile
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    monkeypatch.setattr(auth.ssl, "create_default_context", create_default_context)
    context = auth.build_ssl_context(Config(ca_cert="/tmp/ca.pem"))
    assert created["cafile"] == "/tmp/ca.pem"
    assert context.check_hostname is True and context.verify_mode == ssl.CERT_REQUIRED
    auth.build_ssl_context(Config())
    assert created["cafile"] is None


def test_fetch_identity_transport_failures(monkeypatch):
    config = Config(host="127.0.0.1", tls_pin="aabb", timeout=1)

    def failing(error):
        def urlopen(*args, **kwargs):
            raise error
        return urlopen

    monkeypatch.setattr(auth.urllib.request, "urlopen",
                        failing(urllib.error.HTTPError("url", 503, "nope", {}, None)))
    with pytest.raises(AuthError, match="HTTP 503"):
        auth.fetch_identity(config)
    monkeypatch.setattr(auth.urllib.request, "urlopen",
                        failing(urllib.error.URLError("offline")))
    with pytest.raises(TransportError, match="cannot read /identity"):
        auth.fetch_identity(config)
    monkeypatch.setattr(auth.urllib.request, "urlopen", failing(OSError("socket")))
    with pytest.raises(TransportError):
        auth.fetch_identity(config)
    monkeypatch.setattr(auth.urllib.request, "urlopen", lambda *a, **k: Response(b"not-json"))
    with pytest.raises(TransportError):
        auth.fetch_identity(config)


def test_fetch_identity_validates_and_caches_pin(monkeypatch, capsys):
    calls = []

    def urlopen(request, **kwargs):
        calls.append(request)
        return Response({"deviceSpkiSha256": "sha256:AA:BB", "model": "origin"})

    monkeypatch.setattr(auth.urllib.request, "urlopen", urlopen)
    config = Config(host="127.0.0.1", tls_pin="aabb", timeout=1)
    identity = auth.verify_identity(config)
    assert identity == {"deviceSpkiSha256": "sha256:AA:BB", "model": "origin"}
    assert auth.verify_identity(config) is identity
    assert len(calls) == 1
    assert auth.bearer_headers(Config(token="secret")) == {"Authorization": "Bearer secret"}

    monkeypatch.setattr(auth.urllib.request, "urlopen",
                        lambda *a, **k: Response({"tlsSpkiSha256": "deadbeef"}))
    with pytest.raises(AuthError, match="TLS pin mismatch"):
        auth.fetch_identity(Config(host="127.0.0.1", tls_pin="abcdef", timeout=1))

    remote = Config(host="robot.example", tls_pin="aabb", timeout=1)
    monkeypatch.setattr(auth.urllib.request, "urlopen", lambda *a, **k: Response({}))
    with pytest.raises(AuthError, match="does not expose"):
        auth.fetch_identity(remote)
    remote.tls_pin = None
    with pytest.raises(AuthError, match="require --tls-pin"):
        auth.fetch_identity(remote)

    local = Config(host="127.0.0.1", timeout=1)
    assert auth.fetch_identity(local) == {}
    assert "warning: no TLS pin" in capsys.readouterr().err


def test_main_without_arguments_enters_tui(monkeypatch):
    monkeypatch.setattr(cli, "_run_tui", lambda config: 42)
    assert cli.main([]) == 42
    with pytest.raises(SystemExit):
        cli.main(["--help"])


def test_main_dispatches_commands_and_handles_errors(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_run_tui", lambda config: 6)
    assert cli.main(["--json"]) == 6

    dispatched = []
    monkeypatch.setattr(cli, "dispatch_args", lambda config, args: dispatched.append(args.command) or 0)
    assert cli.main(["health"]) == 0
    assert dispatched == ["health"]

    def fail(*args):
        raise UsageError("bad command")

    monkeypatch.setattr(cli, "dispatch_args", fail)
    assert cli.main(["health"]) == 2
    assert "error: bad command" in capsys.readouterr().err

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "dispatch_args", interrupt)
    assert cli.main(["health"]) == 130
    assert "interrupted" in capsys.readouterr().err

    def invalid(*args):
        raise ValueError("bad value")

    monkeypatch.setattr(cli, "dispatch_args", invalid)
    assert cli.main(["health"]) == 1
    assert "bad value" in capsys.readouterr().err


@pytest.mark.filterwarnings("ignore:'roboparty_cli.cli' found in sys.modules:RuntimeWarning")
def test_real_tui_helper_and_module_entry_point(monkeypatch):
    monkeypatch.setattr(tui_module, "run", lambda config: 7)
    assert cli._run_tui(Config()) == 7
    monkeypatch.setattr(sys, "argv", ["roboparty"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("roboparty_cli.cli", run_name="__main__")
    assert exc.value.code == 7


def test_board_command_passes_arguments_through(monkeypatch, tmp_path):
    script = tmp_path / "motion_player.py"
    script.write_text("# stub\n", encoding="utf-8")
    recorded = {}

    def fake_run(command, check):
        recorded["command"] = command
        recorded["check"] = check
        return Namespace(returncode=0)

    monkeypatch.setattr(commands.subprocess, "run", fake_run)
    parser = commands.build_parser()
    args = parser.parse_args([
        "board", "motion", "--motion_file", "walk.npz",
        "--config_file", "robot.yaml", "--speed", "0.5",
    ])
    config = Config(sample_dir=str(tmp_path))
    output = []
    commands.dispatch_args(config, args, out=output.append)
    assert recorded["check"] is False
    assert recorded["command"][1] == str(script)
    assert "--motion_file" in recorded["command"]
    assert "walk.npz" in recorded["command"]
