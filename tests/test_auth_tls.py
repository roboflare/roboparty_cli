"""TLS SPKI pinning tests: DER parsing, SSLObject proxy and a real self-signed server."""

import hashlib
import http.server
import json
import shutil
import ssl
import subprocess
import threading

import pytest

from roboparty_cli import auth
from roboparty_cli.config import Config
from roboparty_cli.errors import AuthError

# -- DER helpers -------------------------------------------------------


def der(tag, payload):
    if len(payload) < 0x80:
        header = bytes([tag, len(payload)])
    else:
        header = bytes([tag, 0x82]) + len(payload).to_bytes(2, "big")
    return header + payload


def synthetic_certificate(spki_payload=b"spki-bytes"):
    spki = der(0x30, der(0x30, der(0x03, b"\x00" + spki_payload)) + der(0x03, b"\x00" + spki_payload))
    tbs = der(0x30, b"".join([
        der(0xA0, der(0x02, b"\x02")),  # version
        der(0x02, b"\x01"),             # serial
        der(0x30, b""),                 # signature
        der(0x30, b""),                 # issuer
        der(0x30, b""),                 # validity
        der(0x30, b""),                 # subject
        spki,
    ]))
    return der(0x30, tbs + der(0x30, b"") + der(0x03, b"\x00\x01")), spki


class FakeTLSObject:
    def __init__(self, der_bytes=None, handshake_error=None):
        self.der_bytes = der_bytes
        self.handshake_error = handshake_error
        self.handshakes = 0

    def do_handshake(self):
        self.handshakes += 1
        if self.handshake_error:
            raise self.handshake_error

    def getpeercert(self, binary_form=False):
        assert binary_form is True
        return self.der_bytes

    def version(self):
        return "TLSv1.3"


# -- spki_sha256 -------------------------------------------------------


def test_spki_sha256_hashes_the_whole_spki_element():
    certificate, spki = synthetic_certificate()
    assert auth.spki_sha256(certificate) == hashlib.sha256(spki).hexdigest()


def test_spki_sha256_handles_long_form_lengths():
    certificate, spki = synthetic_certificate(b"x" * 300)
    assert auth.spki_sha256(certificate) == hashlib.sha256(spki).hexdigest()


@pytest.mark.parametrize("broken,message", [
    (b"\x30", "truncated"),
    (b"\x30\x80", "unsupported DER length"),
    (b"\x30\x05\x02\x01", "truncated"),
    (b"\x02\x01\x00", "not a DER sequence"),
    (der(0x30, b""), "no tbsCertificate"),
    (der(0x30, der(0x30, der(0x02, b"\x01"))), "incomplete"),
])
def test_spki_sha256_rejects_malformed_certificates(broken, message):
    with pytest.raises(ValueError, match=message):
        auth.spki_sha256(broken)


# -- SSLObject proxy ---------------------------------------------------


def test_pinned_ssl_object_verifies_after_handshake():
    certificate, _ = synthetic_certificate()
    expected = auth.spki_sha256(certificate)
    inner = FakeTLSObject(certificate)
    proxy = auth._PinnedSSLObject(inner, expected)

    proxy.do_handshake()
    assert inner.handshakes == 1
    assert proxy.version() == "TLSv1.3"


def test_pinned_ssl_object_rejects_wrong_pin_missing_cert_and_handshake_errors():
    certificate, _ = synthetic_certificate()
    expected = auth.spki_sha256(certificate)

    with pytest.raises(AuthError, match="peer presented"):
        auth._PinnedSSLObject(FakeTLSObject(certificate), "00").do_handshake()

    with pytest.raises(AuthError, match="presented no certificate"):
        auth._PinnedSSLObject(FakeTLSObject(None), expected).do_handshake()

    want_read = ssl.SSLWantReadError()
    with pytest.raises(ssl.SSLWantReadError):
        auth._PinnedSSLObject(FakeTLSObject(certificate, want_read), expected).do_handshake()


def test_pinned_context_wraps_bio_with_the_proxy():
    context = auth._PinnedSSLContext(ssl.PROTOCOL_TLS_CLIENT, "sha256:AA")
    assert context._expected_pin == "aa"
    proxy = context.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="127.0.0.1")
    assert isinstance(proxy, auth._PinnedSSLObject)
    assert isinstance(proxy._tls_object, ssl.SSLObject)


def test_build_ssl_context_uses_a_pinned_context(monkeypatch):
    monkeypatch.setattr(auth.ssl, "create_default_context", lambda cafile=None: ssl.SSLContext(
        ssl.PROTOCOL_TLS_CLIENT))
    context = auth.build_ssl_context(Config(tls_pin="sha256:AA"))
    assert isinstance(context, auth._PinnedSSLContext)
    assert context.check_hostname is True and context.verify_mode == ssl.CERT_REQUIRED


def test_remote_host_without_pin_fails_before_any_network_io(monkeypatch):
    """The pin requirement must be decided before TLS or HTTP leaves the process."""

    def urlopen(*args, **kwargs):
        raise AssertionError("no network I/O is allowed without a pin")

    monkeypatch.setattr(auth.urllib.request, "urlopen", urlopen)
    with pytest.raises(AuthError, match="require --tls-pin"):
        auth.fetch_identity(Config(host="192.0.2.10", timeout=1))
    with pytest.raises(AuthError, match="require --tls-pin"):
        auth.verify_identity(Config(host="robot.example", timeout=1))


# -- real self-signed TLS ---------------------------------------------

@pytest.fixture(autouse=True)
def _bypass_http_proxies(monkeypatch):
    """Keep loopback requests off any corporate proxy configured on the host."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")


@pytest.fixture
def pinning_server(tmp_path):
    """HTTPS server with a throwaway certificate, reporting a mutable pin in /identity."""
    if shutil.which("openssl") is None:
        pytest.skip("openssl is required to generate a throwaway certificate")

    key = tmp_path / "key.pem"
    cert = tmp_path / "cert.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True, capture_output=True,
    )
    pin = auth.spki_sha256(ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="ascii")))
    state = {"reported": pin}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802 - http.server naming
            body = json.dumps({"tlsSpkiSha256": "sha256:" + state["reported"],
                               "model": "roboto-origin"}).encode()
            self.send_response(200 if self.path == "/identity" else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certfile=str(cert), keyfile=str(key))
    server.socket = server_context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {"port": server.server_address[1], "pin": pin, "state": state, "ca_cert": str(cert)}
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_fetch_identity_accepts_the_certificate_pin(pinning_server):
    config = Config(
        host="127.0.0.1", port=pinning_server["port"], timeout=5,
        tls_pin="sha256:" + pinning_server["pin"], ca_cert=pinning_server["ca_cert"],
    )
    identity = auth.fetch_identity(config)
    assert identity["model"] == "roboto-origin"


def test_fetch_identity_reports_server_side_pin_mismatch(pinning_server):
    pinning_server["state"]["reported"] = "deadbeef"
    config = Config(
        host="127.0.0.1", port=pinning_server["port"], timeout=5,
        tls_pin="sha256:" + pinning_server["pin"], ca_cert=pinning_server["ca_cert"],
    )
    with pytest.raises(AuthError, match="TLS pin mismatch"):
        auth.fetch_identity(config)


def test_fetch_identity_binds_the_pin_to_the_peer_certificate(pinning_server):
    """A server that echoes the expected pin cannot satisfy a pin the certificate lacks."""
    wrong_pin = "11" * 32
    pinning_server["state"]["reported"] = wrong_pin
    config = Config(
        host="127.0.0.1", port=pinning_server["port"], timeout=5,
        tls_pin="sha256:" + wrong_pin, ca_cert=pinning_server["ca_cert"],
    )
    with pytest.raises(AuthError, match="peer presented"):
        auth.fetch_identity(config)
