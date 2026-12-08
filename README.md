<div align="center">
<a name="readme-top"></a>

# roboparty_cli

**A Python control plane for RoboParty ROBOTO ORIGIN robots.**

[English](./README.md) · [简体中文](./README_cn.md)

[![][release-shield]][release-link] [![][language-shield]][language-link] [![][license-shield]][license-link] [![][lastcommit-shield]][lastcommit-link]
<br/>
</div>

<details>
<summary><kbd>Table of contents</kbd></summary>

#### TOC

**Get started**

- [✨ Features](#-features)
- [🏗️ Architecture](#️-architecture)
- [🧩 Modules](#-modules)
- [🚀 Quick start](#-quick-start)

**CLI & deploy**

- [🧰 Command line](#-command-line)
- [🔗 Pairing](#-pairing)
- [🎮 Interactive mode](#-interactive-mode)
- [🛳 Deployment](#-deployment)
- [🔨 Development](#-development)

**Architecture & SDK**

- [🐋 Session runtime](#-session-runtime)
- [🌐 WebSocket transport](#-websocket-transport)
- [🧠 Telemetry buffer & history](#-telemetry-buffer--history)
- [♻️ Ownership recovery](#️-ownership-recovery)
- [🔌 roboparty.v1 compatibility](#-robopartyv1-compatibility)
- [🤝 Board SDK bridge](#-board-sdk-bridge)

**SDK**

- [📦 Client examples](#-client-examples)

**Trust & governance**

- [🔏 Trust store security](#-trust-store-security)
- [🛡️ Governed execution](#️-governed-execution)
- [📚 Documentation](#-documentation)
- [📝 License](#-license)
- [🤝 Engineering conventions](#-engineering-conventions)

</details>

## ✨ Features

`roboparty` gives every operator the same control shape — authenticate, acquire a lease, send framed input, read telemetry, then release — while the transport layer decides whether frames are JSON or protobuf:

- 🧩 **Dual transport** — `/ws-json` uses text JSON frames compatible with `json_gateway.py`; `/ws` uses `roboparty.v1` `Envelope` binary frames with subprotocol `roboparty.v2.proto` (lease and heartbeat stay JSON text frames on both).
- 🔏 **Fail-closed security** — Bearer token in headers only, mandatory TLS SPKI pin for remote hosts, hostname verification always on, no trust-all fallback.
- 🔗 **Pairing & app keys** — `pair --uri` registers a local EC P-256 key from the robot's signed QR code, then every command exchanges it for a JWT via challenge-response. The pin recorded while pairing is reused, so a paired remote robot needs no `--tls-pin`; the private key lives in a `0600` file and no token is ever written to disk.
- 🎮 **Shared session** — one-shot commands and the TUI share `Session`: lease ownership, background heartbeat (`1s`), input refresh (`20Hz`) and a telemetry buffer.
- 🛑 **Explicit stop semantics** — `estop` latches a software stop; `estop-clear` clears it (the TUI reacquires control, one-shot commands must run `lease acquire` again). `move stop` is never gated on the lease. `reset` is admin-only and is *not* an emergency stop.
- 📦 **Board SDK wrappers** — `board motors|imu|motion|set-zero` call upstream `roboparty_example` scripts under `/opt/roboparty/sample`; hardware drivers are never reimplemented.
- 🧪 **Protocol tests** — unit tests cover JSON/proto builders, lease/heartbeat/release ordering, error codes, CLI dispatch and TUI key handling.

> **Compatibility boundary:** legacy `AT+*` text commands and UDP control are disabled in rp_server v2. This CLI never emits them.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🏗️ Architecture

A thin client over the authoritative `roboparty.v1` contract: `cli.py` parses commands, `commands.py` owns behavior, `session.py` owns ownership/lifecycle, and `transport.py` + `protocol.py` own framing.

### Tech stack

![roboparty_cli architecture](./arch.png)

The diagram shows the client layers: console, command surface, session ownership, transport/protocol framing, and auth/config; `roboparty_rp_server` is the only control endpoint.

### Data flow

A command flows through pin verification, WSS connection, lease acquisition, framed control and telemetry; `Session` is the single source of truth for ownership and freshness.

![roboparty_cli data flow](./dataflow.png)

The flow is fail-closed: identity pin verification precedes WSS connection, and every control frame requires an active lease plus fresh input. Heartbeat and input refresh keep ownership alive; `estop` or `lease.release` terminates it.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🧩 Modules

| Module | What it is |
|---|---|
| **`cli.py`** | Console entry point; no arguments means interactive TUI, any subcommand means one-shot execution. |
| **`commands.py`** | Shared command table and handlers for query, telemetry, movement, safety and board wrappers. |
| **`session.py`** | Persistent connection, lease state machine, heartbeat, jog loop and telemetry buffer. |
| **`transport.py`** | Synchronous WebSocket client with a header keyword shim for `websockets` 10.x / 11+. |
| **`protocol.py`** | JSON packet builders, protobuf `Envelope` builders, decoding and error mapping. |
| **`auth.py`** | `GET /identity` pin verification, SSL context construction, Bearer headers and the automatic token upgrade. |
| **`pairing.py`** | Pairing URI parsing, Ed25519 device-signature check, EC P-256 app keys, `/pair/register` and the credential store. |
| **`app_auth.py`** | `/ws-json` challenge-response login that exchanges the paired app key for a JWT. |
| **`config.py`** | CLI/environment precedence, loopback detection and WebSocket URL construction. |
| **`errors.py`** | Exit-code-bearing error types and `CONTROL_BUSY` / `CONTROL_STOPPED` mapping. |
| **`tui.py`** | curses UI: status bar, command log, telemetry panel, line editor and jog hotkeys. |

> **Ownership boundary:** lease TTL is `3000ms` and input freshness is `500ms`. Heartbeat alone does not keep stale joystick input alive.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🚀 Quick start

```bash
# 1. install (the JSON transport needs nothing else)
python3 -m pip install -e .

# optional: protobuf mode (policy/reset) needs the roboparty_proto bindings.
# The Debian package already ships them; a source install fetches the wheel
# attached to each release (it is not on PyPI) and then the extra:
#   python3 -m pip install ./roboparty_proto-*-py3-none-any.whl
#   python3 -m pip install -e '.[proto]'

# 2. configure the control plane
export RP_SERVICE_TOKEN='<32+ char service token or paired App JWT>'
export ROBOPARTY_TLS_PIN='<tlsSpkiSha256 from rp-server-pair>'
export ROBOPARTY_HOST='127.0.0.1'

# 3. verify identity and health
roboparty health
roboparty identity

# 4. move (one-shot commands take and drop the lease themselves)
roboparty move forward --duration 1 --speed 0.6

# 5. enter the interactive TUI
roboparty
```

> For a remote robot the TLS pin is mandatory: pass `--tls-pin` / `ROBOPARTY_TLS_PIN`, or run `pair --uri` once and the stored pin is reused from then on. Self-signed certificates additionally require `--ca-cert /path/to/tls.crt`.
>
> Plain `ws://` is only permitted with `--insecure-local` on a loopback host. Tokens are never placed in URLs.
>
> A one-shot `lease acquire` cannot outlive its process, so it cannot be followed by a separate `move` command. Hold a lease across commands with the TUI, or from Python with `with Session(config).open(acquire=True)`.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🧰 Command line

The `roboparty` binary is both a one-shot controller and the interactive shell. Global options must precede the subcommand.

```bash
# Query / telemetry
roboparty health
roboparty identity
roboparty status
roboparty sysinfo
roboparty telemetry --duration 3 --types imu,battery,motors

# Ownership / movement
roboparty lease acquire
roboparty lease release
roboparty lease status
roboparty move forward --duration 1 --speed 0.6
roboparty move back --duration 0.5
roboparty move left --duration 0.5
roboparty move right --duration 0.5
roboparty move stop
roboparty button x
roboparty enable  # X (enable) → A (reset) → B (inference)

# Safety / protobuf-only
roboparty estop
roboparty estop-clear
roboparty --transport proto policy start --name walk
roboparty --transport proto policy stop --name walk
roboparty --transport proto reset

# Board SDK wrappers
roboparty board motors
roboparty board imu
roboparty board motion --motion_file walk.npz --config_file robot.yaml --speed 0.5
roboparty board set-zero

# Pairing (see the Pairing section)
roboparty --host 192.168.1.20 pair --uri 'roboparty://pair?data=...'
roboparty --host 192.168.1.20 pair --forget
```

> `policy` and `reset` are exposed only on binary `/ws`; they require `--transport proto`. `policy start` and `reset` acquire the lease first; `policy stop` never does, so it works while another controller holds the lease. `reset` additionally requires `admin` scope and clears motor errors — it is not an emergency stop.
>
> A one-shot `lease acquire` is released when its process exits. Hold a lease across commands with the TUI or `with Session(config).open(acquire=True)`.
>
> `button` accepts 17 names, but the JSON gateway maps only 12 (`a`, `b`, `x`, `y`, `lb`, `rb`, `ltb`, `rtb`, `du`, `dd`, `dl`, `dr`). `ls`, `rs`, `start`, `select` and `mode` exist only on the protobuf path; on `--transport json` they fail fast with exit `7` instead of being dropped silently.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🔗 Pairing

`roboparty` can register itself with a robot and authenticate with an app key instead of a service token. The URI comes from the robot's QR code (or the localhost-only `POST /pair/code`) and is signed with the robot's Ed25519 device key, so a stale or edited QR code is rejected before anything is registered.

```bash
# 1. read the one-shot URI on the robot itself (localhost-only endpoint)
curl -sX POST http://127.0.0.1:9000/pair/code | jq -r .uri

# 2. register this machine and run a challenge-response self-check
roboparty --host 192.168.1.20 pair --uri 'roboparty://pair?data=...'

# 3. no token needed afterwards: the CLI exchanges its app key for a JWT
roboparty --host 192.168.1.20 health
roboparty --host 192.168.1.20 --transport proto lease acquire

# 4. re-pair with a new code, or remove the local key
roboparty --host 192.168.1.20 pair --uri '<new URI>' --force
roboparty --host 192.168.1.20 pair --forget
```

- The app private key (EC P-256) is stored in `~/.config/roboparty/paired.json` with mode `0600`, one entry per `host:port`; `--pair-file` / `ROBOPARTY_PAIR_FILE` move it elsewhere. It is the only credential the CLI writes to disk — JWTs are never persisted.
- `pair` verifies the TLS pin carried by the URI before the 6-digit code is sent, and refuses URIs that are expired, forged, or issued without TLS. The app public key is DER SPKI base64, and `appKeyId` is `sha256(DER)[:16]`.
- The URI also records `tlsPin`; commands for that `host:port` fall back to it, so a paired remote robot needs no `--tls-pin` and no service token. An explicit `--tls-pin` always wins.
- `expiresAt` from `POST /pair/code` is float **seconds** (`time.time() + ttl`). The CLI accepts seconds or milliseconds, and verifies the signature over the value exactly as received.
- Token precedence is unchanged: `--token` > `RP_SERVICE_TOKEN` / `ROBOPARTY_TOKEN` > paired app key. Any command that needs credentials logs in automatically and reuses the JWT for the rest of the process.
- The JWT expires after 900s. The TUI re-authenticates and reconnects when the server drops the session, re-acquiring the lease when it still can; a one-shot command simply logs in again on its next run. Long unattended control can still use a service token.
- Pairing issues a `read`+`control` app key and never `admin` (`/pair/register` takes no scopes), so `reset` on a paired robot needs an admin service token (`--token` / `RP_SERVICE_TOKEN`). Without it the server answers `FORBIDDEN`, which the CLI maps to exit `3`.
- Pairing codes are single-use and allow three attempts; `/pair/register` is unauthenticated by design. The CLI never retries, and never logs the code, the private key or the JWT.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🎮 Interactive mode

Run `roboparty` with no arguments to enter the curses TUI. It keeps one WebSocket alive, refreshes input while moving, and releases the lease on exit. Because the server revokes control 500ms after the last control frame, holding a movement key after a pause takes the lease back instead of being rejected with `LEASE_REQUIRED`.

![roboparty interactive mode demo](./interactive.gif)

The demo shows pin verification, lease acquisition, `help` / Tab completion, live telemetry, `F1` jog mode with `W` held, `estop` / `estop-clear`, and a clean `exit` that releases control.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🛳 Deployment

The CLI is a client of `roboparty_rp_server`; the service must already run on the robot (default `0.0.0.0:9000`). Configuration is supplied through environment variables and global flags.

### 1. Configure

Copy the values you need into your shell or service environment:

```bash
export RP_SERVICE_TOKEN='<token>'
export ROBOPARTY_TLS_PIN='<spki-sha256>'
```

Neither value is mandatory if the robot hands out a pairing URI: `roboparty --host <robot> pair --uri 'roboparty://pair?data=...'` stores an app key and logs in for you (see [🔗 Pairing](#-pairing)). A service token still wins whenever both are configured.

| Variable | Default | Description |
|---|---|---|
| `ROBOPARTY_HOST` | `127.0.0.1` | rp_server address. |
| `ROBOPARTY_PORT` | `9000` | rp_server port. |
| `RP_SERVICE_TOKEN` / `ROBOPARTY_TOKEN` | *(empty)* | Bearer token; CLI `--token` wins. |
| `ROBOPARTY_TLS_PIN` | *(empty)* | Expected `tlsSpkiSha256`; **required** for non-loopback. |
| `ROBOPARTY_CA_CERT` | *(empty)* | PEM trust anchor for a self-signed certificate. |
| `ROBOPARTY_TRANSPORT` | `json` | `json` or `proto`. |
| `ROBOPARTY_DEVICE_ID` | `roboparty-cli` | Header `device_id` for protobuf frames. |
| `ROBOPARTY_SAMPLE_DIR` | `/opt/roboparty/sample` | Directory containing upstream example scripts. |
| `ROBOPARTY_PAIR_FILE` | `~/.config/roboparty/paired.json` | Paired app keys (one entry per `host:port`, mode `0600`). |
| `ROBOPARTY_INSECURE_LOCAL` | `0` | Enables `ws://`; rejected for non-loopback hosts. |

> `.env` files are not read by this CLI; export variables in the invoking shell or service unit.

### 2. Build

**Method A — editable install:**

```bash
python3 -m pip install -e .
# protobuf mode (optional): install the roboparty_proto wheel first, then
# python3 -m pip install -e '.[proto]'
```

**Method B — Debian package:**

```bash
sudo apt-get install -y debhelper dpkg-dev
dpkg-buildpackage -us -uc -b
sudo dpkg -i ../roboparty-cli_*.deb
```

> The Debian package is `Architecture: all` and installs the launcher at `/usr/bin/roboparty`.

### 3. Run

```bash
roboparty --version
roboparty --help
roboparty health
roboparty identity
TERM=xterm-256color roboparty  # help → lease acquire → move forward → exit
```

Smoke-test without hardware: start the bundled mock server in one shell and point the CLI at it.

```bash
scripts/dev_run.sh --mock --port 9000
# in another shell (loopback needs no pin, plain ws:// needs --insecure-local)
roboparty --insecure-local --token dev health
roboparty --insecure-local --token dev move forward --duration 1
roboparty --insecure-local --token dev telemetry --duration 3
roboparty --insecure-local --token dev --transport proto lease acquire
```

> The mock pushes sample `battery` / `imu` frames on connect, so the telemetry command prints something; pass `--no-telemetry` to `dev_run.sh` for a silent server.
>
> The mock decodes binary `Envelope` frames only when `roboparty_proto` is installed; lease and heartbeat stay JSON on both endpoints. `policy` and `reset` run against it once the bindings are present, and are rejected with `LEASE_REQUIRED` unless the session holds the lease (`policy stop` is exempt).
>
> The mock also models the server's lease lifecycle: input frames must come from the lease holder, and control expires `500ms` after the last one (heartbeats do not count) with a pushed `lease/expired` frame, so expired-lease recovery can be exercised without hardware.

### 4. Production deployment

```bash
export RP_SERVICE_TOKEN='<strong random service token, >= 32 chars>'
export ROBOPARTY_TLS_PIN='<pin from rp-server-pair>'
export ROBOPARTY_CA_CERT='/etc/rp-server/auth/tls.crt'
export ROBOPARTY_TRANSPORT='proto'
```

- Use `read` scope for query commands and `control` for movement; `admin` is only needed for `reset`, and pairing never grants it, so `reset` needs a service token even on a paired robot.
- Rotate the service token through `RP_SERVICE_TOKEN`; pairing revocation invalidates App JWTs immediately.
- Prefer `--transport proto` on the robot when `roboparty_proto` is installed; keep `/ws-json` for lightweight diagnostics.
- Lease and heartbeat are JSON text frames on **both** endpoints; only `control`, `button`, `stop`, `policy_command` and `reset` use the binary `Envelope` on `/ws`.

> A successful `estop` is a **software** stop only. Verify motor and physical E-stop state out of band before approaching the robot.

### 5. Client state & identity

`GET /identity` is fetched once per `Config` and cached. It returns `serial`, `model`, `machineId` and `spkiSha256` / `tlsSpkiSha256`. The CLI pins the peer certificate's SPKI during the TLS handshake and additionally compares the identity fields before opening any WebSocket.

```bash
roboparty --json identity
```

> A pin mismatch aborts before any control frame is sent. A missing pin on a non-loopback host is rejected before the TLS handshake, so no request reaches the robot.

### 6. TLS trust & local debug

#### Verifying the pin

The SSL context keeps `check_hostname=True` and `CERT_REQUIRED`; `--ca-cert` adds a self-signed trust anchor and there is no trust-all mode. When a pin is configured the context also verifies the peer certificate after the handshake: it hashes the certificate's `subjectPublicKeyInfo` and aborts with exit code `3` unless it matches the pin. The `/identity` field comparison is an additional consistency check, not the authority.

#### Local loopback debug

`--insecure-local` downgrades to `ws://` / `http://` only when `host` resolves to loopback. It is rejected for any remote address.

### 7. Volumes

| Path | Purpose |
|---|---|
| `/opt/roboparty/sample` | Upstream `roboparty_example` scripts invoked by `board`. |
| `/etc/rp-server/auth/tls.crt` | Typical PEM trust anchor passed via `--ca-cert`. |
| `~/.cache` *(none required)* | No token or telemetry cache: the only file this CLI writes is the paired app key (`~/.config/roboparty/paired.json`, mode `0600`). |

### 8. Intranet / air-gapped deployment

- Copy the wheel (`dist/*.whl`) or the `.deb` into the robot; install with `pip install` or `dpkg -i`.
- The `.deb` ships `roboparty_cli`, the `/usr/bin/roboparty` launcher **and** the `roboparty_proto` bindings, so protobuf mode only needs `python3-protobuf (>= 4.21)` (a Recommends, installed by apt unless disabled).
- `.github/workflows/release.yml` builds the bindings from a pinned `roboparty_rp_server` commit with that repo's `scripts/build_proto_wheel.py` before `dpkg-buildpackage`, and attaches the same wheel to the release; move the pin (repository variable `ROBOPARTY_PROTO_REF`) only when the contract changes.
- Supply the TLS pin from the out-of-band pairing URI; do not rely on a public CA in an air-gapped network.
- Use `ROBOPARTY_TRANSPORT=json` on distributions whose protobuf runtime is older than 4.21; the bindings cannot be imported there, but JSON and pairing still work.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🔨 Development

| Target | Effect |
|---|---|
| `python3 -m pytest -q` | Run protocol, CLI, session and TUI unit tests. |
| `python3 -m pip install -e .` | Install the `roboparty` console entry point. |
| `python3 -m build` | Build wheel and sdist into `dist/`. |
| `dpkg-buildpackage -us -uc -b` | Build the Debian `all` package. |
| `roboparty --help` | Print the full command surface. |

`python3 -m build` provisions its own build requirements; `--no-isolation` reuses the interpreter's setuptools and wheel, so run it only when those are at least setuptools 77 (the PEP 639 `license` metadata is rejected by older versions).

### E2E tests

| Command | Effect |
|---|---|
| `scripts/dev_run.sh --mock --port 9000` | Start the bundled mock rp_server for offline checks; it pushes sample telemetry and only accepts text frames on both `/ws-json` and `/ws`. |
| `roboparty health && roboparty identity` | Verify HTTP discovery and TLS pin resolution. |
| `TERM=xterm-256color roboparty` | Manually exercise TUI history, jog, estop and lease release. |
| `roboparty --transport proto policy start --name walk` | Verify protobuf-only commands once `python3-protobuf (>= 4.21)` is installed. |

> Report control failures with the command, server response and `roboparty identity` output. Never paste tokens.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🐋 Session runtime

`Session` owns one WebSocket for the whole command or TUI lifetime. It starts a receiver thread, a heartbeat thread (`1s`) and, while jogging, a control thread (`20Hz`). All sends pass through one lock, so heartbeat and control frames cannot interleave mid-frame.

| Thread | Interval | Responsibility |
|---|---|---|
| receiver | blocking `recv(0.5s)` | Decode JSON/Envelope frames, feed telemetry buffer and response queue. |
| heartbeat | `1s` | Renew the 3000ms lease TTL. |
| jog | `20Hz` | Send held-direction frames and a neutral frame on release. |

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🌐 WebSocket transport

Two endpoints are supported; they are selected by `--transport`.

| Endpoint | Frames | Commands | Notes |
|---|---|---|---|
| `/ws-json` | text JSON | `control`, `lease.*`, `heartbeat`, `stop`, telemetry | Default; no protobuf dependency. |
| `/ws` | binary `Envelope` + text JSON | `control`, `button`, `stop`, `policy_command`, `reset` (binary); `lease.*`, `heartbeat` (text JSON) | Needs the `roboparty_proto` bindings (shipped in the `.deb`) and subprotocol `roboparty.v2.proto`. |

> Lease frames stay JSON on `/ws` on purpose: the server routes any other binary body into the control-lease handler and answers `LEASE_REQUIRED`, so a binary `lease_command` can never acquire control over WebSocket.

> Echoed `conn` / `query` frames are decoded but never sent by the CLI.

> The `websockets` 10.x `extra_headers` and 11+ `additional_headers` spellings are handled by a shim in `transport.py`.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🧠 Telemetry buffer & history

`Session.telemetry_snapshot()` keeps the latest `imu`, `battery` and `motors` frames in a thread-safe dict. The TUI renders them in the right panel at `5–10Hz`; one-shot `telemetry` prints new frames until `--duration` elapses.

The command editor keeps an in-memory history with `Up` / `Down` and `Tab` completion driven by `COMMAND_TREE` from `commands.py`. Nothing is persisted to disk.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## ♻️ Ownership recovery

Loss of lease or a stop latch is never silently repaired:

- `CONTROL_BUSY` → exit code `4`; another controller owns the robot.
- `CONTROL_STOPPED` → exit code `5`; run `roboparty estop-clear`, then acquire again.
- Disconnect → threads stop; `Session.close()` *attempts* a neutral frame and a lease release, and prints a warning when the link is already gone. Reconnect does **not** resume control.
- Idle input (`input_timeout_s`, 500ms) → the server revokes control and pushes `lease/expired`; the client drops its lease state, the TUI shows `lease=lost`, and a held movement key re-acquires the lease on its own. A manual `lease acquire` always sends a frame.

> The TUI shows lease state (`acquired` / `lost` / `released`) and the last error in the status bar; it never takes a lease another controller owns and never auto-clears a latch.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🔌 roboparty.v1 compatibility

Binary mode builds `Envelope` messages with `header.timestamp_ms`, `header.sequence` and `header.device_id`.

| Body | CLI use |
|---|---|
| `control` / `button` | joystick and button frames. |
| `query` | decoded only; the CLI uses HTTP discovery instead. |
| `policy_command` | `policy start` / `stop`. |
| `stop` | latched software stop and clear. |
| `reset` | admin-only motor error clear. |

> `lease_command` is deliberately not built: `commands.proto` reserves it for stream transports (serial/Bluetooth), and a binary lease body on `/ws` is rejected with `LEASE_REQUIRED`. Lease and heartbeat travel as JSON text frames.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🤝 Board SDK bridge

`board` wraps the upstream example scripts rather than embedding hardware code.

| Command | Script | Purpose |
|---|---|---|
| `board motors` | `motors_py_example.py` | CAN motor enumeration and MIT control demo. |
| `board imu` | `imu_py_example.py` | HiPNUC serial/CAN IMU stream. |
| `board motion` | `motion_player.py` | `.npz` playback at 200Hz. |
| `board set-zero` | `set_zero.py` | Interactive zero-position calibration. |

Arguments after `board motors|imu|set-zero` are handed to the script verbatim, so upstream flags such as `--rate 50` work without a `--` separator.

> Missing scripts or SDK packages produce an actionable error, never a silent downgrade.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 📦 Client examples

This repository ships the Python client. Other language clients are maintained upstream and follow the same protocol contract.

| Language | Install | Package / module |
|---|---|---|
| Python | `python3 -m pip install -e .` | `roboparty_cli` (protobuf mode: install the `roboparty_proto` wheel first, then `-e '.[proto]'`; the `.deb` already ships it) |
| Python (CLI) | `python3 -m pip install -e .` | `roboparty` console script |
| Board SDK | `sudo dpkg -i roboparty-py-example_*.deb` | `/opt/roboparty/sample` |

Every example follows the same flow:

1. **one-shot** — `roboparty health` / `roboparty identity`
2. **own the robot** — `with Session(config).open(acquire=True)` or the TUI; one-shot CLI commands take and drop the lease per invocation
3. **act and observe** — `move` / `button` / `telemetry`
4. **release** — `lease release`, exit the context manager, or exit the TUI

### Python

```python
from roboparty_cli.config import Config
from roboparty_cli.session import Session

config = Config(token="...", tls_pin="...", host="127.0.0.1")
with Session(config).open(acquire=True) as session:
    session.move("forward", duration=1.0, speed=0.6)
```

### Error handling & limits

```python
from roboparty_cli.errors import CliError, LeaseError, StoppedError

try:
    session.acquire()
except LeaseError:
    ...
except StoppedError:
    ...
except CliError as exc:
    print("exit code:", exc.exit_code)
```

### Other languages

Clients in other languages are maintained upstream and follow the same protocol contract; they are not part of this repository.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🔏 Trust store security

- **Python client** — relies on the host `ca-certificates` plus an optional `--ca-cert` trust anchor; it bundles no trust store.
- **TLS pin** — `tlsSpkiSha256` from pairing is pinned to the peer certificate's SPKI at the TLS layer; a mismatch aborts with exit code `3` before any control frame. The `/identity` field is only a secondary consistency check.
- **Tokens** — headers only; never in URLs, logs or `README` examples.
- **App key** — the paired EC P-256 private key is the only credential written to disk (`paired.json`, mode `0600` inside a `0700` directory); JWTs stay in memory and expire after 900s.

```bash
roboparty --json identity | jq -r '.tlsSpkiSha256 // .spkiSha256'
```

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🛡️ Governed execution

Every control frame crosses one ownership boundary: `Session` must hold a lease and input must be fresh.

| Variable / flag | Default | Meaning |
|---|---|---|
| `--transport` | `json` | `json` (`/ws-json`) or `proto` (`/ws`). |
| `--insecure-local` | off | Allows plaintext only for loopback. |
| `--tls-pin` | env / required | Fail-closed pin for remote hosts. |
| `estop` | n/a | Latches software stop; clears only with `estop-clear`. |

### `lease/safety enforcement`

`CONTROL_BUSY`, `CONTROL_STOPPED`, auth failures and protobuf dependency errors map to distinct exit codes (`4`, `5`, `3`, `7`). The CLI never bypasses them.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 📚 Documentation

| Document | Purpose |
|---|---|
| [`README.md`](./README.md) | This page, English. |
| [`README_cn.md`](./README_cn.md) | Simplified Chinese mirror. |
| [`pyproject.toml`](./pyproject.toml) | Packaging and optional protobuf extra. |
| [`debian/`](./debian) | Debian package metadata. |
| [`roboparty_rp_server`](https://gitee.com/bangeek/roboparty_rp_server) | Authoritative protocol and server contract. |
| [`roboparty_example`](https://gitee.com/bangeek/roboparty_example) | Board-side SDK scripts. |

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 📝 License

MIT. See [LICENSE](./LICENSE).

<div align="right">

[![][back-to-top]](#readme-top)

</div>

## 🤝 Engineering conventions

- `src/roboparty_cli/` is the single source of truth for commands; do not fork command logic into the TUI.
- Protocol fields must follow `roboparty.v1` and `json_gateway.py`; no compatibility shims for legacy `AT+*`.
- Any new command needs a unit test in `tests/` and an entry in `COMMAND_TREE`.
- Security defaults are fail-closed: no trust-all, no token in URL, no implicit lease takeover.

<div align="right">

[![][back-to-top]](#readme-top)

</div>

---

<div align="center">

Copyright © 2026 [roboflare][org]. <br/>
This project is [MIT](./LICENSE) licensed.

</div>

<!-- LINK GROUP -->

[org]: https://github.com/roboflare
[release-shield]: https://img.shields.io/github/v/release/roboflare/roboparty_cli?style=flat-square&labelColor=black&color=555
[release-link]: https://github.com/roboflare/roboparty_cli/releases
[language-shield]: https://img.shields.io/badge/language-Python-555?style=flat-square&labelColor=black
[language-link]: https://www.python.org/
[license-shield]: https://img.shields.io/github/license/roboflare/roboparty_cli?style=flat-square&labelColor=black&color=555
[license-link]: ./LICENSE
[lastcommit-shield]: https://img.shields.io/github/last-commit/roboflare/roboparty_cli?style=flat-square&labelColor=black&color=555
[lastcommit-link]: https://github.com/roboflare/roboparty_cli/commits/main
[back-to-top]: https://img.shields.io/badge/-BACK_TO_TOP-151515?style=flat-square
