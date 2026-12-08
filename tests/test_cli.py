import io
import json
from argparse import Namespace

import pytest

from roboparty_cli import auth, cli, commands
from roboparty_cli.config import Config
from roboparty_cli.errors import AuthError, UsageError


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


def test_main_without_arguments_enters_tui(monkeypatch):
    monkeypatch.setattr(cli, "_run_tui", lambda config: 42)
    assert cli.main([]) == 42
    with pytest.raises(SystemExit):
        cli.main(["--help"])


def test_tls_pin_mismatch_is_rejected(monkeypatch):
    class Response:
        def read(self):
            return json.dumps({"tlsSpkiSha256": "deadbeef", "model": "roboto-origin"}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(auth.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    config = Config(host="robot.local", tls_pin="abcdef", timeout=1)
    with pytest.raises(AuthError):
        auth.verify_identity(config)
    assert auth.normalise_pin("sha256:AA:BB") == "aabb"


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
