"""Pairing URI parsing, device signature checks, key material and the credential store."""

import base64
import hashlib
import http.server
import io
import json
import os
import stat
import threading
import time
import urllib.error

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from roboparty_cli import pairing
from roboparty_cli.config import Config
from roboparty_cli.errors import AuthError, TransportError, UsageError


def device():
    """An Ed25519 device key plus the /identity document that exposes it."""
    key = ed25519.Ed25519PrivateKey.generate()
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    identity = {
        "devicePublicKey": base64.b64encode(der).decode("ascii"),
        "deviceSpkiSha256": hashlib.sha256(der).hexdigest(),
    }
    return key, identity


def payload_data(identity, **overrides):
    data = {
        "version": 1,
        "code": "123456",
        "expiresAt": int(time.time() * 1000) + 300000,
        "tlsEnabled": True,
        "tlsSpkiSha256": "sha256:AA:BB",
        "deviceSpkiSha256": identity["deviceSpkiSha256"],
        "softwareSn": "sn",
        "serial": "serial",
        "machineId": "machine",
    }
    data.update(overrides)
    return data


def uri_for_bytes(blob):
    encoded = base64.urlsafe_b64encode(blob).decode("ascii").rstrip("=")
    return "roboparty://pair?data=" + encoded


def signed_uri(key, data):
    signature = key.sign(pairing.canonical_payload(data).encode("utf-8"))
    signed = dict(data)
    if "signature" not in signed:
        signed["signature"] = base64.b64encode(signature).decode("ascii")
    return uri_for_bytes(json.dumps(signed, separators=(",", ":")).encode("utf-8"))


def test_canonical_payload_matches_android_vectors():
    """Byte-identical to ProtocolTest.kt:394-403 so both clients sign the same string."""
    full = {
        "code": "123456", "deviceSpkiSha256": "device", "expiresAt": 99,
        "machineId": "machine", "serial": "serial", "softwareSn": "sn",
        "tlsEnabled": True, "tlsSpkiSha256": "tls", "version": 1,
    }
    assert pairing.canonical_payload(full) == (
        '{"code":"123456","deviceSpkiSha256":"device","expiresAt":99,'
        '"machineId":"machine","serial":"serial","softwareSn":"sn",'
        '"tlsEnabled":true,"tlsSpkiSha256":"tls","version":1}')
    empty = {
        "code": "123456", "deviceSpkiSha256": None, "expiresAt": 99,
        "machineId": None, "serial": None, "softwareSn": None,
        "tlsEnabled": False, "tlsSpkiSha256": None, "version": 1,
    }
    assert pairing.canonical_payload(empty) == (
        '{"code":"123456","deviceSpkiSha256":null,"expiresAt":99,'
        '"machineId":null,"serial":null,"softwareSn":null,'
        '"tlsEnabled":false,"tlsSpkiSha256":null,"version":1}')


def test_parse_pairing_uri_reads_a_signed_payload():
    key, identity = device()
    payload = pairing.parse_pairing_uri(signed_uri(key, payload_data(identity)))
    assert payload.code == "123456"
    assert payload.tls_spki_sha256 == "sha256:AA:BB"
    assert payload.device_spki_sha256 == identity["deviceSpkiSha256"]
    assert payload.signature
    assert payload.canonical.startswith('{"code":"123456"')

    upper = signed_uri(key, payload_data(identity)).replace("roboparty://pair", "ROBOPARTY://PAIR")
    assert pairing.parse_pairing_uri(upper).code == "123456"


@pytest.mark.parametrize("uri,message", [
    (1234, "must be a string"),
    ("roboparty://[pair?data=x", "malformed"),
    ("https://pair?data=abc", "not a pairing URI"),
    ("roboparty://pair", "no data parameter"),
    ("roboparty://pair?other=1", "no data parameter"),
    ("roboparty://pair?data=***", "not valid base64url"),
    ("roboparty://pair?data=" + "A" * 9000, "larger than"),
])
def test_parse_pairing_uri_rejects_bad_envelopes(uri, message):
    with pytest.raises(UsageError, match=message):
        pairing.parse_pairing_uri(uri)


@pytest.mark.parametrize("blob,message", [
    (b"[1, 2]", "not a JSON object"),
    (b"\xff\xfe", "valid UTF-8 JSON"),
    (b"NaN", "valid UTF-8 JSON"),
])
def test_parse_pairing_uri_rejects_bad_json(blob, message):
    with pytest.raises(UsageError, match=message):
        pairing.parse_pairing_uri(uri_for_bytes(blob))


@pytest.mark.parametrize("overrides,error,message", [
    ({"version": "1"}, UsageError, "integer version"),
    ({"version": True}, UsageError, "integer version"),
    ({"version": 2}, AuthError, "unsupported pairing URI version"),
    ({"code": "12345"}, UsageError, "invalid code"),
    ({"code": 123456}, UsageError, "invalid code"),
    ({"expiresAt": "soon"}, UsageError, "numeric expiresAt"),
    ({"expiresAt": True}, UsageError, "numeric expiresAt"),
    ({"expiresAt": 1}, AuthError, "expired"),
    ({"tlsEnabled": False}, AuthError, "without TLS"),
    ({"tlsSpkiSha256": ""}, AuthError, "no TLS SPKI pin"),
    ({"deviceSpkiSha256": None}, AuthError, "no device SPKI pin"),
    ({"signature": None}, UsageError, "no signature"),
    ({"signature": "!!"}, UsageError, "not valid base64"),
])
def test_parse_pairing_uri_validates_fields(overrides, error, message):
    key, identity = device()
    uri = signed_uri(key, payload_data(identity, **overrides))
    with pytest.raises(error, match=message):
        pairing.parse_pairing_uri(uri)


def test_parse_pairing_uri_accepts_every_expires_at_unit():
    """rp_server signs float seconds; older fixtures used epoch milliseconds."""
    key, identity = device()

    seconds = time.time() + 300
    payload = pairing.parse_pairing_uri(
        signed_uri(key, payload_data(identity, expiresAt=seconds)))
    assert payload.expires_at == int(seconds * 1000)
    # The signed canonical string keeps the wire value untouched.
    assert json.dumps(seconds) in payload.canonical

    whole_seconds = int(time.time()) + 300
    payload = pairing.parse_pairing_uri(
        signed_uri(key, payload_data(identity, expiresAt=whole_seconds)))
    assert payload.expires_at == whole_seconds * 1000
    assert '"expiresAt":{}'.format(whole_seconds) in payload.canonical

    milliseconds = seconds * 1000
    payload = pairing.parse_pairing_uri(
        signed_uri(key, payload_data(identity, expiresAt=milliseconds)))
    assert payload.expires_at == int(milliseconds)


def test_parse_pairing_uri_rejects_a_non_finite_expires_at():
    """`1e400` is valid JSON that json.loads turns into inf."""
    _, identity = device()
    blob = {
        "version": 1, "code": "123456", "expiresAt": 0, "tlsEnabled": True,
        "tlsSpkiSha256": "sha256:AA:BB", "deviceSpkiSha256": identity["deviceSpkiSha256"],
        "softwareSn": "sn", "serial": "serial", "machineId": "machine",
        "signature": "c2ln",
    }
    raw = json.dumps(blob, separators=(",", ":")).replace('"expiresAt":0', '"expiresAt":1e400')
    with pytest.raises(UsageError, match="non-finite expiresAt"):
        pairing.parse_pairing_uri(uri_for_bytes(raw.encode("utf-8")))


def test_parse_pairing_uri_rejects_a_past_expiry_in_seconds():
    key, identity = device()
    with pytest.raises(AuthError, match="expired"):
        pairing.parse_pairing_uri(
            signed_uri(key, payload_data(identity, expiresAt=time.time() - 60)))


def test_verify_pairing_payload_accepts_the_device_signature():
    key, identity = device()
    payload = pairing.parse_pairing_uri(signed_uri(key, payload_data(identity)))
    pairing.verify_pairing_payload(payload, identity)


def test_verify_pairing_payload_rejects_a_wrong_pin():
    key, identity = device()
    payload = pairing.parse_pairing_uri(
        signed_uri(key, payload_data(identity, deviceSpkiSha256="deadbeef")))
    with pytest.raises(AuthError, match="device key pin mismatch"):
        pairing.verify_pairing_payload(payload, identity)


def test_verify_pairing_payload_rejects_a_forged_signature():
    key, identity = device()
    data = payload_data(identity)
    signature = key.sign(pairing.canonical_payload(data).encode("utf-8"))
    forged = dict(data, code="999999")
    signed = dict(forged, signature=base64.b64encode(signature).decode("ascii"))
    payload = pairing.parse_pairing_uri(
        uri_for_bytes(json.dumps(signed, separators=(",", ":")).encode("utf-8")))
    with pytest.raises(AuthError, match="signature does not match"):
        pairing.verify_pairing_payload(payload, identity)


def test_device_public_key_error_paths():
    key, identity = device()
    payload = pairing.parse_pairing_uri(signed_uri(key, payload_data(identity)))
    with pytest.raises(AuthError, match="identity is not a JSON object"):
        pairing.verify_pairing_payload(payload, None)
    with pytest.raises(AuthError, match="does not expose devicePublicKey"):
        pairing.verify_pairing_payload(payload, {"model": "roboto"})
    with pytest.raises(AuthError, match="not valid base64"):
        pairing.verify_pairing_payload(payload, {"devicePublicKey": "!!!"})
    with pytest.raises(AuthError, match="not valid base64"):
        pairing.verify_pairing_payload(payload, {"devicePublicKey": "kéy"})
    with pytest.raises(AuthError, match="not a DER public key"):
        pairing.verify_pairing_payload(
            payload, {"devicePublicKey": base64.b64encode(b"nope").decode()})
    ec_der = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    with pytest.raises(AuthError, match="not an Ed25519 key"):
        pairing.verify_pairing_payload(
            payload, {"devicePublicKey": base64.b64encode(ec_der).decode()})


def test_generate_and_load_app_key_roundtrip():
    generated = pairing.generate_app_key()
    entry = {
        "appKeyId": generated.app_key_id,
        "privateKeyPem": generated.private_key_pem,
        "publicKeyDerBase64": generated.public_key_der_base64,
    }
    assert generated.app_key_id == pairing.app_key_id(
        base64.b64decode(generated.public_key_der_base64))
    key = pairing.load_app_key(entry)
    assert key.curve.name == "secp256r1"


def test_load_app_key_error_paths():
    generated = pairing.generate_app_key()
    entry = {
        "appKeyId": generated.app_key_id,
        "privateKeyPem": generated.private_key_pem,
    }
    with pytest.raises(AuthError, match="carry no private key"):
        pairing.load_app_key({"appKeyId": "x"})
    with pytest.raises(AuthError, match="carry no private key"):
        pairing.load_app_key("nope")
    with pytest.raises(AuthError, match="unreadable"):
        pairing.load_app_key({"appKeyId": "x", "privateKeyPem": "not a pem"})
    other = ec.generate_private_key(ec.SECP384R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    with pytest.raises(AuthError, match="not an EC P-256 key"):
        pairing.load_app_key({"appKeyId": "x", "privateKeyPem": other.decode()})
    with pytest.raises(AuthError, match="does not match appKeyId"):
        pairing.load_app_key(dict(entry, appKeyId="deadbeef"))


def test_credential_store_roundtrip(tmp_path):
    pair_file = tmp_path / "nested" / "paired.json"
    config = Config(host="10.0.0.5", port=9443, pair_file=str(pair_file))
    assert pairing.load_credentials(config) == {}
    assert pairing.load_entry(config) is None
    assert pairing.forget_credentials(config) is False

    entry = {"appKeyId": "abc", "privateKeyPem": "pem", "deviceName": "cli"}
    pairing.save_credentials(config, entry)
    assert stat.S_IMODE(os.stat(pair_file).st_mode) == 0o600
    assert pairing.load_entry(config) == entry

    other = Config(host="10.0.0.6", port=9443, pair_file=str(pair_file))
    pairing.save_credentials(other, {"appKeyId": "def"})
    assert pairing.load_entry(other)["appKeyId"] == "def"
    assert pairing.load_entry(config)["appKeyId"] == "abc"

    assert pairing.forget_credentials(config) is True
    assert pairing.load_entry(config) is None
    assert pairing.forget_credentials(config) is False
    assert pairing.load_entry(other)["appKeyId"] == "def"


def test_stored_tls_pin_reads_the_credential_store(tmp_path):
    config = Config(host="10.0.0.5", port=9443, pair_file=str(tmp_path / "paired.json"))
    assert pairing.stored_tls_pin(config) == ""
    pairing.save_credentials(config, {"appKeyId": "abc"})
    assert pairing.stored_tls_pin(config) == ""
    pairing.save_credentials(config, {"appKeyId": "abc", "tlsPin": None})
    assert pairing.stored_tls_pin(config) == ""
    pairing.save_credentials(config, {"appKeyId": "abc", "tlsPin": "SHA256:AA:BB"})
    assert pairing.stored_tls_pin(config) == "aabb"


def test_stored_tls_pin_ignores_a_damaged_store(tmp_path):
    """A broken store must not take down commands that need no credentials."""
    pair_file = tmp_path / "paired.json"
    pair_file.write_text("{not json", encoding="utf-8")
    assert pairing.stored_tls_pin(Config(pair_file=str(pair_file))) == ""


def test_credential_store_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert pairing.credentials_path(Config()) == str(tmp_path / "xdg" / "roboparty" / "paired.json")
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert pairing.credentials_path(Config()) == str(
        tmp_path / "home" / ".config" / "roboparty" / "paired.json")
    override = Config(pair_file=str(tmp_path / "custom.json"))
    assert pairing.credentials_path(override) == str(tmp_path / "custom.json")


def test_credential_store_rejects_damaged_files(tmp_path):
    pair_file = tmp_path / "paired.json"
    config = Config(pair_file=str(pair_file))
    pair_file.write_text("{not json", encoding="utf-8")
    with pytest.raises(AuthError, match="not a readable credential file"):
        pairing.load_credentials(config)
    assert pairing.forget_credentials(config) is True
    assert not pair_file.exists()

    pair_file.write_text(json.dumps({"version": 2, "robots": {}}), encoding="utf-8")
    with pytest.raises(AuthError, match="not a readable credential file"):
        pairing.load_credentials(config)

    pair_file.write_text(json.dumps({"version": 1, "robots": {"h:1": "x"}}), encoding="utf-8")
    with pytest.raises(AuthError, match="malformed entry"):
        pairing.load_credentials(config)

    directory = tmp_path / "dir"
    directory.mkdir()
    with pytest.raises(AuthError, match="cannot read"):
        pairing.load_credentials(Config(pair_file=str(directory)))


def test_write_document_reports_io_errors(tmp_path, monkeypatch):
    blocked = tmp_path / "blocked"
    blocked.write_text("file", encoding="utf-8")
    monkeypatch.setattr(pairing, "load_credentials", lambda config: {})
    with pytest.raises(AuthError, match="cannot create"):
        pairing.save_credentials(Config(pair_file=str(blocked / "paired.json")), {})

    def failing_replace(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(pairing.os, "replace", failing_replace)
    pair_file = tmp_path / "paired.json"
    with pytest.raises(AuthError, match="cannot write"):
        pairing.save_credentials(Config(pair_file=str(pair_file)), {})
    assert not pair_file.exists()
    assert not list(tmp_path.glob(".paired-*"))


def test_opener_never_follows_redirects():
    import urllib.request

    plain = pairing._opener(None)
    assert not any(isinstance(handler, urllib.request.HTTPRedirectHandler)
                   for handler in plain.handlers)
    assert not any(isinstance(handler, urllib.request.HTTPSHandler)
                   for handler in plain.handlers)
    with_https = pairing._opener(object())
    https = [handler for handler in with_https.handlers
             if isinstance(handler, urllib.request.HTTPSHandler)]
    assert len(https) == 1


class FakeResponse:
    def __init__(self, document):
        self.document = document

    def read(self):
        return json.dumps(self.document).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeOpener:
    def __init__(self, result):
        self.result = result
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        assert timeout == 5.0
        if isinstance(self.result, Exception):
            raise self.result
        return FakeResponse(self.result)


def register_fixture(monkeypatch, result):
    generated = pairing.generate_app_key()
    opener = FakeOpener(result)
    monkeypatch.setattr(pairing, "_opener", lambda context: opener)
    config = Config(identity={"ok": True})
    return generated, opener, config


def stub_payload():
    return pairing.PairingPayload(
        code="123456", expires_at=1, tls_spki_sha256="pin",
        device_spki_sha256="pin", signature=b"sig", canonical="{}")


def test_register_app_posts_the_public_key(monkeypatch):
    generated, opener, config = register_fixture(monkeypatch, None)
    opener.result = {"ok": True, "appKeyId": generated.app_key_id, "replaced": ["old"]}
    app_key, replaced = pairing.register_app(
        config, stub_payload(), generated.public_key_der_base64, "cli")
    assert app_key == generated.app_key_id
    assert replaced == ["old"]
    request = opener.requests[0]
    assert request.get_method() == "POST"
    assert request.full_url.endswith("/pair/register")
    assert json.loads(request.data) == {
        "code": "123456",
        "appPublicKey": generated.public_key_der_base64,
        "deviceName": "cli",
    }


def test_register_app_handles_missing_replaced(monkeypatch):
    generated, opener, config = register_fixture(monkeypatch, None)
    opener.result = {"ok": True, "appKeyId": generated.app_key_id, "replaced": "nope"}
    assert pairing.register_app(
        config, stub_payload(), generated.public_key_der_base64, "cli")[1] == []


def http_error(body, status=400):
    return urllib.error.HTTPError(
        "https://robot/pair/register", status, "Bad Request", {}, io.BytesIO(body))


def test_register_app_surfaces_server_error_codes(monkeypatch):
    generated = pairing.generate_app_key()
    payload = pairing.PairingPayload(
        code="123456", expires_at=1, tls_spki_sha256="pin",
        device_spki_sha256="pin", signature=b"sig", canonical="{}")
    generated, _, config = register_fixture(
        monkeypatch, http_error(b'{"error":{"code":"PAIR_CODE_INVALID","message":"bad code"}}'))
    with pytest.raises(AuthError, match="PAIR_CODE_INVALID: bad code \\(the pairing code"):
        pairing.register_app(config, payload, generated.public_key_der_base64, "cli")


def test_register_app_error_paths(monkeypatch):
    generated = pairing.generate_app_key()
    payload = pairing.PairingPayload(
        code="123456", expires_at=1, tls_spki_sha256="pin",
        device_spki_sha256="pin", signature=b"sig", canonical="{}")
    generated, _, config = register_fixture(monkeypatch, http_error(b"not json"))
    with pytest.raises(AuthError, match="HTTP 400"):
        pairing.register_app(config, payload, generated.public_key_der_base64, "cli")

    generated, _, config = register_fixture(
        monkeypatch, http_error(b'{"error":{"code":"PAIR_CODE_LOCKED"}}'))
    with pytest.raises(AuthError, match="PAIR_CODE_LOCKED: no detail"):
        pairing.register_app(config, payload, generated.public_key_der_base64, "cli")

    generated, _, config = register_fixture(
        monkeypatch, http_error(b'{"error":{"code":"SOMETHING_NEW","message":"boom"}}'))
    with pytest.raises(AuthError, match="SOMETHING_NEW: boom$"):
        pairing.register_app(config, payload, generated.public_key_der_base64, "cli")

    generated, _, config = register_fixture(monkeypatch, http_error(b'{"ok": false}'))
    with pytest.raises(AuthError, match="HTTP 400"):
        pairing.register_app(config, payload, generated.public_key_der_base64, "cli")

    generated, _, config = register_fixture(
        monkeypatch, urllib.error.URLError("offline"))
    with pytest.raises(TransportError, match="registration failed"):
        pairing.register_app(config, payload, generated.public_key_der_base64, "cli")

    generated, _, config = register_fixture(monkeypatch, [1, 2])
    with pytest.raises(TransportError, match="non-object response"):
        pairing.register_app(config, payload, generated.public_key_der_base64, "cli")

    generated, _, config = register_fixture(monkeypatch, {"ok": False})
    with pytest.raises(AuthError, match="unexpected response"):
        pairing.register_app(config, payload, generated.public_key_der_base64, "cli")

    generated, _, config = register_fixture(
        monkeypatch, {"ok": True, "appKeyId": "someone-else"})
    with pytest.raises(AuthError, match="unexpected response"):
        pairing.register_app(config, payload, generated.public_key_der_base64, "cli")


def test_register_app_refuses_without_a_pin():
    generated = pairing.generate_app_key()
    payload = pairing.PairingPayload(
        code="123456", expires_at=1, tls_spki_sha256="pin",
        device_spki_sha256="pin", signature=b"sig", canonical="{}")
    with pytest.raises(AuthError, match="require --tls-pin"):
        pairing.register_app(Config(host="10.0.0.5", port=9443), payload,
                             generated.public_key_der_base64, "cli")


class RedirectHandler(http.server.BaseHTTPRequestHandler):
    """Answers the first POST with 302; a second request would mean a bypass."""

    requests = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        type(self).requests.append(self.path)
        self.send_response(302)
        self.send_header("Location", "https://192.0.2.1/pair/register")
        self.send_header("Content-Length", "0")
        self.end_headers()


def test_register_app_never_follows_a_redirect(monkeypatch):
    """A 3xx must fail instead of replaying the code and key to another host."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                 "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")

    RedirectHandler.requests = []
    server = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config = Config(host="127.0.0.1", port=server.server_address[1],
                        insecure_local=True, identity={"ok": True})
        key = pairing.generate_app_key()
        with pytest.raises(AuthError, match="HTTP 302"):
            pairing.register_app(config, stub_payload(), key.public_key_der_base64, "cli")
    finally:
        server.shutdown()
        thread.join(timeout=2)
    assert RedirectHandler.requests == ["/pair/register"]
