"""Bearer authentication and TLS SPKI pin verification."""

from __future__ import annotations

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


def build_ssl_context(config):
    if config.scheme == "http":
        return None
    if config.ca_cert:
        context = ssl.create_default_context(cafile=config.ca_cert)
    else:
        context = ssl.create_default_context()
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def fetch_identity(config, context=None):
    """Fetch and cache GET /identity, enforcing the configured TLS pin."""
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

    expected = normalise_pin(config.tls_pin)
    observed = (
        normalise_pin(identity.get("tlsSpkiSha256"))
        or normalise_pin(identity.get("spkiSha256"))
        or normalise_pin(identity.get("deviceSpkiSha256"))
    )
    if expected and observed and expected != observed:
        raise AuthError("TLS pin mismatch: expected {}, server reported {}".format(expected, observed))
    if expected and not observed:
        raise AuthError("robot identity does not expose a TLS SPKI pin")
    if not expected and not config.loopback:
        raise AuthError("remote connections require --tls-pin (or ROBOPARTY_TLS_PIN)")
    if not expected:
        print("warning: no TLS pin configured; trusting CA only (local debug)", file=sys.stderr)
    config.identity = identity
    return identity


def verify_identity(config, context=None):
    return fetch_identity(config, context)


def bearer_headers(config):
    return {"Authorization": "Bearer {}".format(config.require_token())}
