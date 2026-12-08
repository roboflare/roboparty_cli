"""Pairing URIs, app key material and the on-disk credential store.

The wire contract is shared with the Android app: the QR payload is
base64url(JSON), signed with the robot's Ed25519 device key over a
sorted-key "canonical" JSON string, and the registered app key is an EC
P-256 key whose ``appKeyId`` is ``sha256(DER SPKI)[:16]``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from . import auth
from .errors import AuthError, TransportError, UsageError

PAIRING_SCHEME = "roboparty://pair"
PAIR_REGISTER_PATH = "/pair/register"
MAX_PAYLOAD_BYTES = 8192
CODE_LENGTH = 6

# rp_server signs time.time() + ttl (float seconds), while the repository's own
# fixtures used epoch milliseconds. Anything below this is treated as seconds.
EXPIRY_SECONDS_MAX = 100_000_000_000

# Exactly the keys the robot signs, in the order json.dumps(sort_keys=True) emits.
SIGNED_KEYS = (
    "code",
    "deviceSpkiSha256",
    "expiresAt",
    "machineId",
    "serial",
    "softwareSn",
    "tlsEnabled",
    "tlsSpkiSha256",
    "version",
)

REGISTER_HINTS = {
    "PAIR_CODE_INVALID": "the pairing code is unknown or already used",
    "PAIR_CODE_LOCKED": "too many failed attempts; ask the robot for a new code",
    "PAIR_RATE_LIMITED": "too many requests; wait and retry",
    "INVALID_PUBLIC_KEY": "the robot rejected the app public key",
    "INVALID_PARAMS": "the robot rejected the request parameters",
}


@dataclass(frozen=True)
class PairingPayload:
    """A decoded and validated pairing URI payload."""

    code: str
    # Epoch milliseconds, normalised from the wire value (seconds or millis).
    expires_at: int
    tls_spki_sha256: str
    device_spki_sha256: str
    signature: bytes
    canonical: str


@dataclass(frozen=True)
class AppKey:
    """A locally generated app key, ready to store in the credential file."""

    app_key_id: str
    private_key_pem: str
    public_key_der_base64: str


def app_key_id(der):
    """The identifier the server derives from an app's DER SPKI public key."""
    return hashlib.sha256(bytes(der)).hexdigest()[:16]


def _is_int(value):
    # bool is an int subclass; `"version": true` must not pass as 1.
    return isinstance(value, int) and not isinstance(value, bool)


def _expiry_ms(value):
    """Normalise expiresAt to epoch milliseconds.

    rp_server signs ``time.time() + ttl`` (float seconds), older fixtures used
    epoch milliseconds, and a JSON literal such as ``1e400`` parses to inf.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise UsageError("pairing payload has no numeric expiresAt")
    if not math.isfinite(value):
        raise UsageError("pairing payload has a non-finite expiresAt")
    return int(value * 1000) if value < EXPIRY_SECONDS_MAX else int(value)


def _reject_constant(value):
    raise ValueError("non-finite number in pairing payload: {}".format(value))


def canonical_payload(data):
    """Serialise the signed subset exactly the way the robot signs it."""
    subset = {key: data.get(key) for key in SIGNED_KEYS}
    return json.dumps(subset, sort_keys=True, separators=(",", ":"))


def parse_pairing_uri(uri):
    """Decode a ``roboparty://pair?data=...`` URI and validate its payload."""
    if not isinstance(uri, str):
        raise UsageError("pairing URI must be a string")
    try:
        split = urllib.parse.urlsplit(uri.strip())
    except ValueError as exc:
        raise UsageError("pairing URI is malformed: {}".format(exc))
    prefix = "{}://{}".format(split.scheme.lower(), split.netloc.lower())
    if prefix != PAIRING_SCHEME:
        raise UsageError("not a pairing URI: expected roboparty://pair?data=...")
    values = urllib.parse.parse_qs(split.query).get("data") or []
    if not values:
        raise UsageError("pairing URI has no data parameter")
    encoded = values[0]
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise UsageError("pairing payload is larger than {} bytes".format(MAX_PAYLOAD_BYTES))
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise UsageError("pairing payload is not valid base64url")
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError):
        raise UsageError("pairing payload is not valid UTF-8 JSON")
    if not isinstance(data, dict):
        raise UsageError("pairing payload is not a JSON object")

    version = data.get("version")
    if not _is_int(version):
        raise UsageError("pairing payload has no integer version")
    if version != 1:
        raise AuthError("unsupported pairing URI version: {}".format(version))

    code = data.get("code")
    if not isinstance(code, str) or len(code) != CODE_LENGTH:
        raise UsageError("pairing payload carries an invalid code")
    expires_at = _expiry_ms(data.get("expiresAt"))
    if expires_at <= int(time.time() * 1000):
        raise AuthError("pairing code expired; ask the robot for a new one")
    if data.get("tlsEnabled") is not True:
        raise AuthError("pairing URI was issued without TLS; refusing to pair over plaintext")

    tls_pin = data.get("tlsSpkiSha256")
    if not isinstance(tls_pin, str) or not auth.normalise_pin(tls_pin):
        raise AuthError("pairing URI carries no TLS SPKI pin")
    device_pin = data.get("deviceSpkiSha256")
    if not isinstance(device_pin, str) or not auth.normalise_pin(device_pin):
        raise AuthError("pairing URI carries no device SPKI pin")

    signature = data.get("signature")
    if not isinstance(signature, str) or not signature:
        raise UsageError("pairing payload carries no signature")
    try:
        signature_bytes = base64.b64decode(signature.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise UsageError("pairing signature is not valid base64")

    return PairingPayload(
        code=code,
        expires_at=expires_at,
        tls_spki_sha256=tls_pin,
        device_spki_sha256=device_pin,
        signature=signature_bytes,
        canonical=canonical_payload(data),
    )


def device_public_key(identity):
    """Load the robot's Ed25519 device key from a ``/identity`` document."""
    if not isinstance(identity, dict):
        raise AuthError("robot identity is not a JSON object")
    encoded = identity.get("devicePublicKey")
    if not isinstance(encoded, str) or not encoded:
        raise AuthError("robot identity does not expose devicePublicKey")
    try:
        der = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise AuthError("robot devicePublicKey is not valid base64")
    try:
        key = serialization.load_der_public_key(der)
    except (ValueError, TypeError):
        raise AuthError("robot devicePublicKey is not a DER public key")
    if not isinstance(key, ed25519.Ed25519PublicKey):
        raise AuthError("robot devicePublicKey is not an Ed25519 key")
    return der, key


def verify_pairing_payload(payload, identity):
    """Check the device pin and the Ed25519 signature over the canonical payload."""
    der, key = device_public_key(identity)
    expected = auth.normalise_pin(payload.device_spki_sha256)
    observed = hashlib.sha256(der).hexdigest()
    if not hmac.compare_digest(observed, expected):
        raise AuthError("device key pin mismatch: URI pins {}, robot presents {}".format(
            expected, observed))
    try:
        key.verify(payload.signature, payload.canonical.encode("utf-8"))
    except InvalidSignature:
        raise AuthError("pairing URI signature does not match the robot device key")


def generate_app_key():
    """Create the EC P-256 key pair used for challenge-response logins."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    der = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    return AppKey(
        app_key_id=app_key_id(der),
        private_key_pem=pem.decode("ascii"),
        public_key_der_base64=base64.b64encode(der).decode("ascii"),
    )


def load_app_key(entry):
    """Load the stored private key and re-derive its id so tampering is caught."""
    pem = entry.get("privateKeyPem") if isinstance(entry, dict) else None
    stored = entry.get("appKeyId") if isinstance(entry, dict) else None
    if not isinstance(pem, str) or not pem:
        raise AuthError("stored credentials carry no private key; run 'roboparty pair --forget'")
    try:
        private_key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    except (ValueError, TypeError):
        raise AuthError("stored private key is unreadable; run 'roboparty pair --forget'")
    if not isinstance(private_key, ec.EllipticCurvePrivateKey) or private_key.curve.name != "secp256r1":
        raise AuthError("stored private key is not an EC P-256 key")
    der = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if app_key_id(der) != stored:
        raise AuthError("stored private key does not match appKeyId; run 'roboparty pair --forget'")
    return private_key


def robot_key(config):
    """KEY under which one robot's credentials are stored."""
    return "{}:{}".format(config.host, config.port)


def credentials_path(config):
    """Resolve the credential file, honouring --pair-file / ROBOPARTY_PAIR_FILE."""
    configured = getattr(config, "pair_file", None)
    if configured:
        return str(configured)
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "roboparty", "paired.json")


def load_credentials(config):
    """Read the credential file; a missing file is an empty store, garbage is an error."""
    path = credentials_path(config)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise AuthError("cannot read {}: {}".format(path, exc))
    try:
        document = json.loads(raw)
    except ValueError:
        document = None
    if (not isinstance(document, dict) or document.get("version") != 1
            or not isinstance(document.get("robots"), dict)):
        raise AuthError(
            "{} is not a readable credential file; run 'roboparty pair --forget'".format(path))
    robots = {}
    for key, entry in document["robots"].items():
        if not isinstance(entry, dict):
            raise AuthError(
                "{} has a malformed entry for {}; run 'roboparty pair --forget'".format(path, key))
        robots[str(key)] = entry
    return robots


def load_entry(config):
    """Return the stored credentials for this host, or None."""
    return load_credentials(config).get(robot_key(config))


def stored_tls_pin(config):
    """The TLS SPKI pin recorded when this robot was paired, or ``""``.

    A damaged credential file must not break commands that do not need
    credentials (``health`` / ``identity``), so read errors behave like
    "no stored pin" here; the credentialed paths still report the damage.
    """
    try:
        entry = load_entry(config)
    except AuthError:
        return ""
    if not entry:
        return ""
    return auth.normalise_pin(entry.get("tlsPin"))


def _write_document(path, document):
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        handle_fd, temporary = tempfile.mkstemp(dir=directory, prefix=".paired-", suffix=".tmp")
    except OSError as exc:
        raise AuthError("cannot create {}: {}".format(directory, exc))
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)
    except OSError as exc:
        raise AuthError("cannot write {}: {}".format(path, exc))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save_credentials(config, entry):
    """Store one robot's credentials atomically, keeping the file at 0600."""
    robots = load_credentials(config)
    robots[robot_key(config)] = dict(entry)
    _write_document(credentials_path(config), {"version": 1, "robots": robots})


def forget_credentials(config):
    """Drop this robot's credentials; returns True when something was removed."""
    path = credentials_path(config)
    if not os.path.exists(path):
        return False
    try:
        robots = load_credentials(config)
    except AuthError:
        # A corrupt store cannot be repaired per-robot, so drop it wholesale.
        os.unlink(path)
        return True
    key = robot_key(config)
    if key not in robots:
        return False
    del robots[key]
    _write_document(path, {"version": 1, "robots": robots})
    return True


def _opener(context):
    """A urllib opener without redirect support, so a 3xx cannot bypass the pin."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    if context is not None:
        opener.add_handler(urllib.request.HTTPSHandler(context=context))
    return opener


def _register_error(exc):
    detail = ""
    try:
        document = json.loads(exc.read().decode("utf-8"))
    except (ValueError, OSError, UnicodeDecodeError):
        document = None
    if isinstance(document, dict) and isinstance(document.get("error"), dict):
        error = document["error"]
        code = str(error.get("code") or "PAIR_REGISTER_FAILED")
        message = str(error.get("message") or "no detail")
        hint = REGISTER_HINTS.get(code)
        detail = "{}: {}".format(code, message)
        if hint:
            detail += " ({})".format(hint)
    if not detail:
        detail = "HTTP {}".format(exc.code)
    return "pairing registration rejected: {}".format(detail)


def register_app(config, payload, public_key_b64, device_name):
    """POST /pair/register and return ``(app_key_id, replaced)``."""
    context = auth.build_ssl_context(config)
    # Fail closed before the code is put on the wire.
    auth.fetch_identity(config)
    body = json.dumps({
        "code": payload.code,
        "appPublicKey": public_key_b64,
        "deviceName": device_name,
    }, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        config.http_base + PAIR_REGISTER_PATH,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with _opener(context).open(request, timeout=config.timeout) as response:
            document = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise AuthError(_register_error(exc))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise TransportError("pairing registration failed: {}".format(exc))
    if not isinstance(document, dict):
        raise TransportError("pairing registration returned a non-object response")
    app_key_id_value = document.get("appKeyId")
    expected = app_key_id(base64.b64decode(public_key_b64))
    if document.get("ok") is not True or app_key_id_value != expected:
        raise AuthError("pairing registration returned an unexpected response: {}".format(document))
    replaced = document.get("replaced")
    return expected, list(replaced) if isinstance(replaced, list) else []
