"""Challenge-response login and the automatic token upgrade."""

import base64

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from roboparty_cli import app_auth, auth, pairing
from roboparty_cli.config import Config
from roboparty_cli.errors import AuthError, TransportError


class FakeTransport:
    instances = []
    script = []

    def __init__(self, config, verify_identity=True, headers=None):
        self.config = config
        self.verify_identity = verify_identity
        self.headers = headers
        self.sent = []
        self.inbox = list(type(self).script)
        self.closed = False
        self.timeouts = []
        type(self).instances.append(self)

    def connect(self):
        return self

    def send_json(self, message):
        self.sent.append(message)

    def recv(self, timeout=None):
        self.timeouts.append(timeout)
        if not self.inbox:
            raise TimeoutError("empty")
        item = self.inbox.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


@pytest.fixture
def transport(monkeypatch):
    FakeTransport.instances = []
    FakeTransport.script = []
    monkeypatch.setattr(app_auth, "Transport", FakeTransport)
    return FakeTransport


def credentials():
    generated = pairing.generate_app_key()
    return generated, {
        "appKeyId": generated.app_key_id,
        "privateKeyPem": generated.private_key_pem,
        "publicKeyDerBase64": generated.public_key_der_base64,
    }


def login_config(tmp_path, **kwargs):
    return Config(host="10.0.0.5", port=9443, pair_file=str(tmp_path / "paired.json"), **kwargs)


def test_challenge_login_signs_the_challenge_and_returns_a_token(transport, tmp_path):
    generated, entry = credentials()
    transport.script = [
        None,
        {"type": "battery", "voltage": 12.0},
        {"type": "challenge", "challenge_code": "abc123", "timestamp": 1},
        {"type": "auth_result", "ok": True, "token": "jwt-token",
         "expires_at": 1234, "protocol_version": 2, "features": []},
    ]
    config = login_config(tmp_path, transport="proto", timeout=7)
    token, expires_at = app_auth.challenge_login(config, entry)

    assert token == "jwt-token"
    assert expires_at == 1234.0
    sent = transport.instances[0]
    assert sent.headers == {}
    assert sent.config.transport == "json"
    assert sent.config.token is None
    assert set(sent.timeouts) == {7}
    assert sent.sent[0] == {"type": "auth_request", "device_id": generated.app_key_id}
    response = sent.sent[1]
    assert response["type"] == "challenge_response"
    assert response["device_id"] == generated.app_key_id
    public_key = serialization.load_der_public_key(
        base64.b64decode(generated.public_key_der_base64))
    public_key.verify(
        base64.b64decode(response["signature"]),
        "{}:{}".format(generated.app_key_id, "abc123").encode("utf-8"),
        ec.ECDSA(hashes.SHA256()),
    )
    assert sent.closed is True
    # The caller's config keeps its own transport choice.
    assert config.transport == "proto"


def test_challenge_login_reads_credentials_from_disk(transport, tmp_path):
    _, entry = credentials()
    config = login_config(tmp_path)
    pairing.save_credentials(config, entry)
    transport.script = [
        {"type": "challenge", "challenge_code": "abc"},
        {"type": "auth_result", "ok": True, "token": "jwt"},
    ]
    assert app_auth.challenge_login(config) == ("jwt", None)


def test_challenge_login_without_credentials_fails(tmp_path):
    config = login_config(tmp_path)
    with pytest.raises(AuthError, match="no pairing credentials"):
        app_auth.challenge_login(config)


def test_challenge_login_requires_an_app_key_id(transport, tmp_path):
    _, entry = credentials()
    with pytest.raises(AuthError, match="carry no appKeyId"):
        app_auth.challenge_login(login_config(tmp_path), {"privateKeyPem": entry["privateKeyPem"]})
    with pytest.raises(AuthError, match="carry no appKeyId"):
        app_auth.challenge_login(login_config(tmp_path), {"appKeyId": "", "privateKeyPem": "x"})


@pytest.mark.parametrize("inbox,error,message", [
    ([{"type": "challenge", "challenge_code": "abc"},
      {"type": "auth_result", "ok": False, "reason": "unknown key"}],
     AuthError, "rejected: unknown key"),
    ([{"type": "challenge", "challenge_code": "abc"},
      {"type": "auth_result", "ok": False}], AuthError, "rejected: no reason given"),
    ([{"type": "challenge", "challenge_code": ""}], AuthError, "empty challenge"),
    ([{"type": "challenge"}], AuthError, "empty challenge"),
    ([{"type": "challenge", "challenge_code": "abc"},
      {"type": "auth_result", "ok": True, "token": ""}], AuthError, "returned no token"),
    ([{"type": "challenge", "challenge_code": "abc"},
      {"type": "auth_result", "ok": True, "token": "jwt", "protocol_version": 1}],
     AuthError, "needs 2"),
    ([{"type": "error", "code": "AUTH_FAILED", "message": "nope"}],
     AuthError, "AUTH_FAILED: nope"),
    ([], AuthError, "did not send challenge"),
])
def test_challenge_login_error_paths(transport, tmp_path, inbox, error, message):
    _, entry = credentials()
    transport.script = list(inbox)
    with pytest.raises(error, match=message):
        app_auth.challenge_login(login_config(tmp_path, timeout=0.25), entry)
    assert transport.instances[0].closed is True


def test_challenge_login_propagates_transport_errors(transport, tmp_path):
    _, entry = credentials()
    transport.script = [TransportError("connection closed")]
    with pytest.raises(TransportError, match="connection closed"):
        app_auth.challenge_login(login_config(tmp_path), entry)


def test_challenge_login_caches_the_identity_on_the_caller_config(
        transport, tmp_path, monkeypatch):
    """The caller's transport must not fetch /identity (and warn) a second time."""
    _, entry = credentials()
    transport.script = [
        {"type": "challenge", "challenge_code": "abc"},
        {"type": "auth_result", "ok": True, "token": "jwt"},
    ]

    def connect(self):
        self.config.identity = {"tlsSpkiSha256": "sha256:AA:BB"}
        return self

    monkeypatch.setattr(transport, "connect", connect)
    config = login_config(tmp_path)
    app_auth.challenge_login(config, entry)
    assert config.identity == {"tlsSpkiSha256": "sha256:AA:BB"}

    cached = login_config(tmp_path)
    cached.identity = {"cached": True}
    app_auth.challenge_login(cached, entry)
    assert cached.identity == {"cached": True}


def test_ensure_token_prefers_an_explicit_token(monkeypatch, transport):
    def explode(config):
        raise AssertionError("must not read credentials when a token is set")

    monkeypatch.setattr(pairing, "load_entry", explode)
    config = Config(token="service-token")
    assert auth.ensure_token(config) == "service-token"
    assert transport.instances == []


def test_ensure_token_returns_none_without_credentials(transport, tmp_path):
    assert auth.ensure_token(login_config(tmp_path)) is None
    assert transport.instances == []


def test_ensure_token_logs_in_and_caches_the_jwt(transport, tmp_path):
    _, entry = credentials()
    config = login_config(tmp_path)
    pairing.save_credentials(config, entry)
    transport.script = [
        {"type": "challenge", "challenge_code": "abc"},
        {"type": "auth_result", "ok": True, "token": "jwt", "expires_at": 99},
    ]
    assert auth.ensure_token(config) == "jwt"
    assert config.token == "jwt"
    assert config.token_expires_at == 99.0
    assert config.paired_login is True
    # A second call short-circuits on the cached token.
    assert auth.ensure_token(config) == "jwt"
    assert len(transport.instances) == 1
