"""Configuration resolution for the CLI and the interactive TUI."""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from typing import Optional

from .errors import UsageError

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9000
DEFAULT_SAMPLE_DIR = "/opt/roboparty/sample"
PROTO_SUBPROTOCOL = "roboparty.v2.proto"


def _env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _is_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() in ("localhost", "ip6-localhost")


@dataclass
class Config:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    token: Optional[str] = None
    tls_pin: Optional[str] = None
    ca_cert: Optional[str] = None
    transport: str = "json"
    timeout: float = 5.0
    json_output: bool = False
    verbose: bool = False
    insecure_local: bool = False
    device_id: str = "roboparty-cli"
    sample_dir: str = DEFAULT_SAMPLE_DIR
    pair_file: Optional[str] = None
    identity: Optional[dict] = field(default=None, repr=False)
    token_expires_at: Optional[float] = field(default=None, repr=False)
    # True when `token` came from challenge-response, so a reconnect must not
    # reuse it past its 900s lifetime.
    paired_login: bool = field(default=False, repr=False)

    @classmethod
    def from_args(cls, args, env=None):
        env = os.environ if env is None else env
        host = getattr(args, "host", None) or env.get("ROBOPARTY_HOST", DEFAULT_HOST)
        port = getattr(args, "port", None) or env.get("ROBOPARTY_PORT", DEFAULT_PORT)
        try:
            port = int(port)
        except (TypeError, ValueError):
            raise UsageError("invalid port: {!r}".format(port))
        if not 1 <= port <= 65535:
            raise UsageError("port must be between 1 and 65535")
        transport = getattr(args, "transport", None) or env.get("ROBOPARTY_TRANSPORT", "json")
        if transport not in ("json", "proto"):
            raise UsageError("--transport must be 'json' or 'proto'")
        config = cls(
            host=str(host),
            port=port,
            token=(getattr(args, "token", None) or env.get("RP_SERVICE_TOKEN")
                   or env.get("ROBOPARTY_TOKEN")),
            tls_pin=(getattr(args, "tls_pin", None) or env.get("ROBOPARTY_TLS_PIN")),
            ca_cert=(getattr(args, "ca_cert", None) or env.get("ROBOPARTY_CA_CERT")),
            transport=transport,
            timeout=float(getattr(args, "timeout", None) or 5.0),
            json_output=bool(getattr(args, "json_output", False)),
            verbose=bool(getattr(args, "verbose", False)),
            insecure_local=bool(getattr(args, "insecure_local", False)) or _env_bool("ROBOPARTY_INSECURE_LOCAL"),
            device_id=str(getattr(args, "device_id", None) or env.get("ROBOPARTY_DEVICE_ID", "roboparty-cli")),
            sample_dir=str(getattr(args, "sample_dir", None) or env.get("ROBOPARTY_SAMPLE_DIR", DEFAULT_SAMPLE_DIR)),
            pair_file=(getattr(args, "pair_file", None) or env.get("ROBOPARTY_PAIR_FILE") or None),
        )
        if not config.tls_pin:
            # Pairing already pinned the robot identity; reuse that pin so a
            # remote host does not need an out-of-band --tls-pin afterwards.
            # Imported lazily: pairing imports auth, which imports errors only.
            from . import pairing

            config.tls_pin = pairing.stored_tls_pin(config) or None
        return config

    @property
    def loopback(self):
        return _is_loopback(self.host)

    @property
    def scheme(self):
        if self.insecure_local:
            if not self.loopback:
                raise UsageError("--insecure-local is only allowed for loopback hosts")
            return "http"
        return "https"

    @property
    def http_base(self):
        return "{}://{}:{}".format(self.scheme, self.host, self.port)

    @property
    def ws_path(self):
        return "/ws" if self.transport == "proto" else "/ws-json"

    @property
    def ws_url(self):
        scheme = "ws" if self.scheme == "http" else "wss"
        return "{}://{}:{}{}".format(scheme, self.host, self.port, self.ws_path)

    def require_token(self):
        if not self.token:
            raise UsageError(
                "Bearer token required: pass --token or set RP_SERVICE_TOKEN "
                "(or run 'roboparty pair --uri ...' to pair this machine)")
        return self.token

    def headers(self):
        return {"Authorization": "Bearer {}".format(self.require_token())}
