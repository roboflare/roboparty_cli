"""Challenge-response login: turn a stored app key into a short-lived JWT."""

from __future__ import annotations

import base64
import dataclasses

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from . import pairing, protocol
from .errors import AuthError
from .transport import Transport

MIN_PROTOCOL_VERSION = 2


def sign_challenge(entry, challenge_code):
    """Sign ``"<appKeyId>:<challenge_code>"`` the way the server expects it."""
    app_key = pairing.load_app_key(entry)
    message = "{}:{}".format(entry["appKeyId"], challenge_code).encode("utf-8")
    signature = app_key.sign(message, ec.ECDSA(hashes.SHA256()))
    return base64.b64encode(signature).decode("ascii")


def _expect(transport, kind, timeout):
    """Read frames until ``kind`` arrives, turning silence into an AuthError."""
    while True:
        try:
            message = transport.recv(timeout=timeout)
        except TimeoutError:
            raise AuthError("robot did not send {} within {:g}s".format(kind, timeout))
        if message is None:
            continue
        if message.get("type") == kind:
            return message
        if message.get("type") == "error":
            raise AuthError("{}: {}".format(message.get("code"), message.get("message")))


def challenge_login(config, entry=None):
    """Return ``(token, expires_at)`` from the /ws-json challenge handshake."""
    entry = pairing.load_entry(config) if entry is None else entry
    if not entry:
        raise AuthError("no pairing credentials for {}:{}; run 'roboparty pair --uri ...'".format(
            config.host, config.port))
    app_key_id = entry.get("appKeyId")
    if not isinstance(app_key_id, str) or not app_key_id:
        raise AuthError("stored credentials carry no appKeyId; run 'roboparty pair --forget'")

    login_config = dataclasses.replace(config, transport="json", token=None)
    transport = Transport(login_config, headers={})
    try:
        transport.connect()
        transport.send_json(protocol.json_auth_request(app_key_id))
        challenge = _expect(transport, "challenge", login_config.timeout)
        code = challenge.get("challenge_code")
        if not isinstance(code, str) or not code:
            raise AuthError("robot sent an empty challenge; refusing to sign it")
        transport.send_json(
            protocol.json_challenge_response(app_key_id, sign_challenge(entry, code)))
        result = _expect(transport, "auth_result", login_config.timeout)
    finally:
        transport.close()

    if result.get("ok") is not True:
        raise AuthError("challenge-response login rejected: {}".format(
            result.get("reason") or "no reason given"))
    if config.identity is None:
        # The login transport already fetched /identity; keep it so the caller's
        # own transport does not fetch (and warn) a second time.
        config.identity = login_config.identity
    token = result.get("token")
    if not isinstance(token, str) or not token:
        raise AuthError("challenge-response login returned no token")
    version = result.get("protocol_version")
    if isinstance(version, int) and version < MIN_PROTOCOL_VERSION:
        raise AuthError("robot speaks protocol {}; the challenge handshake needs {}".format(
            version, MIN_PROTOCOL_VERSION))
    expires_at = result.get("expires_at")
    return token, float(expires_at) if isinstance(expires_at, (int, float)) else None
