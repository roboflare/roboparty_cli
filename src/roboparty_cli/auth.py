"""Bearer authentication and TLS SPKI pin verification."""

from __future__ import annotations

import hashlib
import json
import ssl
import sys
import urllib.error
import urllib.request

from .errors import AuthError, TransportError


def normalise_pin(pin):
    """Normalise an SPKI SHA-256 pin to lowercase hex."""
    if not pin:
        return ""
    value = str(pin).strip().lower()
    if value.startswith("sha256:"):
        value = value[7:]
    return value.replace(":", "").replace(" ", "")


def _der_element(data, offset):
    """Return (tag, content_start, element_end) for the DER element at offset."""
    if offset + 2 > len(data):
        raise ValueError("truncated DER element")
    tag = data[offset]
    length = data[offset + 1]
    cursor = offset + 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4 or cursor + count > len(data):
            raise ValueError("unsupported DER length")
        length = int.from_bytes(data[cursor:cursor + count], "big")
        cursor += count
    end = cursor + length
    if end > len(data):
        raise ValueError("truncated DER element")
    return tag, cursor, end


def _der_children(data, start, end):
    """Return [(tag, element_start, content_start, element_end)] for one DER level."""
    children = []
    cursor = start
    while cursor < end:
        tag, content, stop = _der_element(data, cursor)
        children.append((tag, cursor, content, stop))
        cursor = stop
    return children


def spki_sha256(der):
    """SHA-256 of a certificate's SubjectPublicKeyInfo, i.e. the pin used by pairing."""
    data = bytes(der)
    tag, body, end = _der_element(data, 0)
    if tag != 0x30:
        raise ValueError("certificate is not a DER sequence")
    certificate = _der_children(data, body, end)
    if not certificate or certificate[0][0] != 0x30:
        raise ValueError("certificate has no tbsCertificate")
    _, _, tbs_body, tbs_end = certificate[0]
    fields = _der_children(data, tbs_body, tbs_end)
    if fields and fields[0][0] == 0xA0:
        fields = fields[1:]  # explicit [0] version
    if len(fields) < 6:
        raise ValueError("tbsCertificate is incomplete")
    _, spki_start, _, spki_end = fields[5]
    return hashlib.sha256(data[spki_start:spki_end]).hexdigest()


def verify_peer_pin(tls_object, expected_pin):
    """Compare the peer certificate SPKI against the configured pin."""
    der = tls_object.getpeercert(binary_form=True)
    if not der:
        raise AuthError("peer presented no certificate; cannot verify the TLS pin")
    observed = spki_sha256(der)
    if observed != expected_pin:
        raise AuthError(
            "TLS pin mismatch: expected {}, peer presented {}".format(expected_pin, observed))


class _PinnedSSLObject:
    """Delegate to an SSLObject and enforce the pin once the handshake completes."""

    def __init__(self, tls_object, expected_pin):
        self.__dict__["_tls_object"] = tls_object
        self.__dict__["_expected_pin"] = expected_pin

    def __getattr__(self, name):
        return getattr(self.__dict__["_tls_object"], name)

    def do_handshake(self):
        self._tls_object.do_handshake()
        verify_peer_pin(self._tls_object, self._expected_pin)


class _PinnedSSLContext(ssl.SSLContext):
    """SSLContext that binds the pin to the peer certificate instead of trusting /identity."""

    def __new__(cls, protocol, expected_pin):
        return super().__new__(cls, protocol)

    def __init__(self, protocol, expected_pin):
        super().__init__()
        self._expected_pin = normalise_pin(expected_pin)

    def wrap_socket(self, sock, *args, **kwargs):
        tls = super().wrap_socket(sock, *args, **kwargs)
        try:
            verify_peer_pin(tls, self._expected_pin)
        except BaseException:
            tls.close()
            raise
        return tls

    def wrap_bio(self, incoming, outgoing, *args, **kwargs):
        tls = super().wrap_bio(incoming, outgoing, *args, **kwargs)
        return _PinnedSSLObject(tls, self._expected_pin)


def build_ssl_context(config):
    if config.scheme == "http":
        return None
    pin = normalise_pin(config.tls_pin)
    if pin:
        context = _PinnedSSLContext(ssl.PROTOCOL_TLS_CLIENT, pin)
        if config.ca_cert:
            context.load_verify_locations(cafile=config.ca_cert)
        else:
            context.load_default_certs()
    elif config.ca_cert:
        context = ssl.create_default_context(cafile=config.ca_cert)
    else:
        context = ssl.create_default_context()
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def fetch_identity(config, context=None):
    """Fetch and cache GET /identity, enforcing the configured TLS pin."""
    expected = normalise_pin(config.tls_pin)
    # Fail closed before any TLS handshake or HTTP request leaves the process.
    if not expected and not config.loopback:
        raise AuthError("remote connections require --tls-pin (or ROBOPARTY_TLS_PIN)")
    if config.identity is not None:
        return config.identity
    context = build_ssl_context(config) if context is None else context
    request = urllib.request.Request(
        config.http_base + "/identity",
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=config.timeout, context=context) as response:
            identity = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise AuthError("identity request failed with HTTP {}".format(exc.code))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise TransportError("cannot read /identity: {}".format(exc))

    observed = (
        normalise_pin(identity.get("tlsSpkiSha256"))
        or normalise_pin(identity.get("spkiSha256"))
        or normalise_pin(identity.get("deviceSpkiSha256"))
    )
    if expected and observed and expected != observed:
        raise AuthError("TLS pin mismatch: expected {}, server reported {}".format(expected, observed))
    if expected and not observed:
        raise AuthError("robot identity does not expose a TLS SPKI pin")
    if not expected:
        print("warning: no TLS pin configured; trusting CA only (local debug)", file=sys.stderr)
    config.identity = identity
    return identity


def verify_identity(config, context=None):
    return fetch_identity(config, context)


def bearer_headers(config):
    return {"Authorization": "Bearer {}".format(config.require_token())}


def ensure_token(config):
    """Return a bearer token, logging in with the paired app key when needed.

    Returns None when neither a token nor pairing credentials are available, so
    callers keep their existing "missing token" behaviour (and its exit code).
    """
    if config.token:
        return config.token
    # Imported lazily: app_auth imports transport, which imports this module.
    from . import app_auth, pairing

    entry = pairing.load_entry(config)
    if not entry:
        return None
    token, expires_at = app_auth.challenge_login(config, entry)
    config.token = token
    config.token_expires_at = expires_at
    config.paired_login = True
    return token
