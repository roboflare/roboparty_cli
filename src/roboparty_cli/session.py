"""Long-lived session shared by one-shot commands and the interactive TUI."""

from __future__ import annotations

import queue
import secrets
import sys
import threading
import time

from . import auth, protocol
from .errors import (
    CliError,
    LeaseError,
    ProtoDependencyError,
    StoppedError,
    TransportError,
    server_error,
)
from .transport import Transport

HEARTBEAT_INTERVAL = 1.0
INPUT_INTERVAL = 0.05
# Backoff between control frames that the server rejected because the lease is
# gone; the jog loop keeps the direction so a held key resumes on its own.
LEASE_RETRY_INTERVAL = 0.5
TELEMETRY_TYPES = ("imu", "battery", "motors")
LEASE_TYPES = ("lease", "lease_response")
# rp_server revokes control 500ms after the last control frame and announces it
# with one of these statuses. They describe a lease we no longer own, so they
# can never answer a fresh acquire.
LEASE_REVOKED_STATUSES = ("expired", "released")
LEASE_STALE_STATUSES = ("expired", "released", "heartbeat")


class Session:
    """A single WebSocket connection with lease ownership and input refresh."""

    def __init__(self, config, verify_identity=True):
        self.config = config
        self._verify_identity = verify_identity
        self.transport = Transport(config, verify_identity=verify_identity)
        self.messages = queue.Queue()
        self.telemetry = {}
        self.leased = False
        # True while control is wanted, i.e. after a successful acquire and
        # until an explicit release or a stop latch. The TUI uses it to tell a
        # lease the server revoked from one the operator never asked for.
        self.lease_requested = False
        self.stop_latched = False
        self.last_error = None
        # A fatal error from the receive thread (e.g. missing proto bindings);
        # waiting callers re-raise it instead of reporting a timeout.
        self.receive_error = None
        self.identity = None
        self.output = print
        self._receive_thread = None
        self._heartbeat_thread = None
        self._jog_thread = None
        self._jog_direction = None
        self._jog_speed = 1.0
        self._jog_stop = threading.Event()
        self._stop_heartbeat = threading.Event()
        self._closed = False
        self._lock = threading.RLock()
        self._lease_lock = threading.RLock()

    # -- lifecycle -----------------------------------------------------
    def open(self, acquire=False):
        if self._closed:
            raise TransportError("session is closed")
        # Upgrade a paired app key to a JWT before the WebSocket handshake.
        auth.ensure_token(self.config)
        self.transport.connect()
        self.identity = self.config.identity
        self._receive_thread = threading.Thread(target=self._receive_loop, name="roboparty-rx", daemon=True)
        self._receive_thread.start()
        if acquire:
            self.acquire()
        return self

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.lease_requested = False
        self._stop_heartbeat.set()
        self._jog_stop.set()
        if self.leased:
            # Both frames are best effort, but a failed neutral frame must not
            # prevent the release: otherwise the robot stays leased until the TTL.
            try:
                self.send_control("stop")
            except Exception as exc:
                self._warn("could not send a neutral frame: {}".format(exc))
            try:
                self.release(wait=False)
            except Exception as exc:
                self._warn("could not release the lease: {}".format(exc))
        self.transport.close()
        for thread in (self._jog_thread, self._heartbeat_thread, self._receive_thread):
            if thread and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=0.5)

    def __enter__(self):
        return self.open()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    @property
    def disconnected(self):
        """True once the receive loop ended, i.e. the socket is gone."""
        return self._receive_thread is not None and not self._receive_thread.is_alive()

    def _drop_transport(self):
        """Stop the worker threads and close the socket without releasing."""
        self._stop_heartbeat.set()
        self.stop_jog()
        self.leased = False
        try:
            self.transport.close()
        except Exception:
            pass
        heartbeat = self._heartbeat_thread
        if heartbeat and heartbeat.is_alive() and heartbeat is not threading.current_thread():
            heartbeat.join(timeout=0.5)

    def reconnect(self):
        """Re-authenticate and reopen the socket after the server dropped us.

        A paired app key yields a 900s JWT, so the token is discarded and a new
        challenge login runs before the handshake. The lease is re-acquired when
        this session held it, but the server may have granted it elsewhere in
        the meantime.
        """
        if self._closed:
            raise TransportError("session is closed")
        with self._lock:
            was_leased = self.leased
            self._drop_transport()
            receiver = self._receive_thread
            if receiver and receiver.is_alive() and receiver is not threading.current_thread():
                receiver.join(timeout=0.5)
            if self.config.paired_login:
                self.config.token = None
                self.config.token_expires_at = None
                self.config.paired_login = False
            self.transport = Transport(self.config, verify_identity=self._verify_identity)
            auth.ensure_token(self.config)
            self.transport.connect()
            self.identity = self.config.identity
            self.last_error = None
            self.receive_error = None
            self._receive_thread = threading.Thread(
                target=self._receive_loop, name="roboparty-rx", daemon=True)
            self._receive_thread.start()
            if was_leased:
                self.acquire()
            return self

    def _warn(self, message):
        text = "warning: {}".format(message)
        if self.config.json_output:
            # Keep --json stdout machine-readable.
            print(text, file=sys.stderr)
            return
        self.output(text)

    # -- receiving -----------------------------------------------------
    def _receive_loop(self):
        while not self._closed:
            try:
                message = self.transport.recv(timeout=0.5)
            except TimeoutError:
                continue
            except CliError as exc:
                # Covers both a broken link and a decode failure such as a
                # missing roboparty_proto: hand the real error to the caller
                # instead of letting the thread die and the caller time out.
                self.receive_error = exc
                self.last_error = str(exc)
                break
            if message is None:
                continue
            self._note_lease_frame(message)
            self.messages.put(message)
            if message.get("type") in TELEMETRY_TYPES:
                with self._lock:
                    self.telemetry[message["type"]] = message
            if message.get("type") == "error":
                self.last_error = "{}: {}".format(message.get("code"), message.get("message"))

    def _note_lease_frame(self, message):
        """Mirror the ownership the server reports on every lease frame.

        rp_server pushes ``status=expired`` the moment ``input_timeout_s`` runs
        out; keeping ``leased`` at True would make every later control frame
        silently fail and ``acquire()`` a no-op.
        """
        if message.get("type") not in LEASE_TYPES:
            return
        if protocol.normalise_status(message.get("status")) in LEASE_REVOKED_STATUSES:
            self._mark_unleased()

    def _mark_unleased(self):
        with self._lock:
            self.leased = False
        self._stop_heartbeat.set()

    def recv(self, timeout=None):
        try:
            return self.messages.get(timeout=self.config.timeout if timeout is None else timeout)
        except queue.Empty:
            self._raise_timeout()

    def recv_until(self, predicate, timeout=None):
        """Wait for a matching message; keep unmatched messages queued."""
        deadline = time.monotonic() + (self.config.timeout if timeout is None else timeout)
        skipped = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                for message in skipped:
                    self.messages.put(message)
                self._raise_timeout()
            try:
                message = self.messages.get(timeout=remaining)
            except queue.Empty:
                for item in skipped:
                    self.messages.put(item)
                self._raise_timeout()
            skipped.append(message)
            error = protocol.error_from_message(message)
            if error:
                for item in skipped:
                    self.messages.put(item)
                raise error
            if predicate(message):
                return message

    def _raise_timeout(self):
        """Raise the receive thread's fatal error, or a plain timeout."""
        if self.receive_error is not None:
            raise self.receive_error
        raise TimeoutError("timed out waiting for a server response")

    def telemetry_snapshot(self):
        with self._lock:
            return dict(self.telemetry)

    # -- sending -------------------------------------------------------
    def _send(self, message):
        protocol.send_message(self.transport, message)

    def _control_message(self, direction, speed=1.0, buttons=None):
        axes = protocol.direction_axes(direction, speed)
        sequence = self.transport.next_sequence()
        if self.config.transport == "json":
            return protocol.json_control(sequence, axes=axes, buttons=buttons)
        return protocol.proto_control(self.config, sequence, axes=axes, buttons=buttons)

    def send_control(self, direction, speed=1.0, buttons=None):
        self._send(self._control_message(direction, speed, buttons))

    def press_button(self, name, hold=0.08):
        if name not in protocol.BUTTON_NAMES:
            raise ValueError("unknown button: {}".format(name))
        sequence = self.transport.next_sequence()
        if self.config.transport == "json":
            # Fail fast instead of letting json_gateway drop an unknown key.
            protocol.require_json_button(name)
            self._send(protocol.json_button(sequence, name, True))
            time.sleep(hold)
            self._send(protocol.json_button(sequence + 1, name, False))
        else:
            self._send(protocol.proto_button(self.config, sequence, name, True))
            time.sleep(hold)
            self._send(protocol.proto_button(self.config, sequence + 1, name, False))

    # -- lease ---------------------------------------------------------
    def _lease_message(self, action):
        """Lease frames are JSON text frames on both endpoints.

        commands.proto: "WebSocket clients use the JSON lease messages instead."
        A binary lease_command on /ws is routed into ControlLease.dispatch and
        rejected with LEASE_REQUIRED, so the negotiated transport does not apply.
        """
        return protocol.json_lease(action)

    def _heartbeat_message(self):
        return protocol.json_heartbeat()

    @staticmethod
    def _is_lease(message):
        """Accept both the JSON `lease` frame and the protobuf `lease_response` body."""
        return message.get("type") in LEASE_TYPES

    @staticmethod
    def _is_stale_lease_frame(message):
        """True for frames that report a lease or input we already lost.

        ``released``/``expired`` are notices about the previous lease and
        ``LEASE_REQUIRED`` is the answer to a control frame sent before this
        acquire, so none of them can be mistaken for its reply.
        """
        if message.get("type") in LEASE_TYPES:
            return protocol.normalise_status(message.get("status")) in LEASE_STALE_STATUSES
        return message.get("type") == "error" and message.get("code") == "LEASE_REQUIRED"

    def _discard_stale_lease_frames(self):
        kept = []
        while True:
            try:
                message = self.messages.get_nowait()
            except queue.Empty:
                break
            if not self._is_stale_lease_frame(message):
                kept.append(message)
        for message in kept:
            self.messages.put(message)

    def acquire(self, timeout=None):
        """Take control, and only trust an explicit ``acquired`` answer."""
        with self._lease_lock:
            deadline = time.monotonic() + (self.config.timeout if timeout is None else timeout)
            self._discard_stale_lease_frames()
            self._send(self._lease_message("acquire"))
            expired = None
            while True:
                remaining = max(deadline - time.monotonic(), 0.0)
                try:
                    message = self.recv_until(self._is_lease, timeout=remaining)
                except StoppedError:
                    # The lease frame itself reported CONTROL_STOPPED; latch it so
                    # the status bar and `lease status` show the stop before the
                    # error lands.
                    self.stop_latched = True
                    raise
                except TimeoutError:
                    self._raise_lease_timeout(expired)
                status = protocol.normalise_status(message.get("status"))
                if message.get("code") == "CONTROL_STOPPED" or status == "stopped":
                    self.stop_latched = True
                    raise StoppedError(
                        "CONTROL_STOPPED: run 'roboparty estop-clear' before acquiring control")
                if status in LEASE_REVOKED_STATUSES:
                    self._mark_unleased()
                    if status == "expired":
                        expired = message
                elif status == "heartbeat":
                    continue
                elif status != "acquired":
                    raise TransportError("unexpected lease response: {}".format(message))
                else:
                    self.leased = True
                    self.lease_requested = True
                    self.stop_latched = False
                    if self._heartbeat_thread is None or not self._heartbeat_thread.is_alive():
                        self._stop_heartbeat.clear()
                        self._heartbeat_thread = threading.Thread(
                            target=self._heartbeat_loop, name="roboparty-heartbeat", daemon=True)
                        self._heartbeat_thread.start()
                    return True

    @staticmethod
    def _raise_lease_timeout(expired):
        """Report a lease the server revoked instead of a bare timeout."""
        if expired is None:
            raise TimeoutError("timed out waiting for a server response")
        raise LeaseError(
            "LEASE_EXPIRED: the server released control after {}ms without a control "
            "frame; run 'lease acquire' again".format(
                expired.get("input_timeout_ms") or "500"))

    def release(self, wait=True):
        self.stop_jog()
        self.lease_requested = False
        if not self.leased:
            return True
        self._stop_heartbeat.set()
        self._send(self._lease_message("release"))
        if wait:
            try:
                self.recv_until(self._is_lease, timeout=2.0)
            except (TimeoutError, CliError):
                pass
        self.leased = False
        return True

    def _heartbeat_loop(self):
        while True:
            self._stop_heartbeat.wait(HEARTBEAT_INTERVAL)
            heartbeat_over = self._stop_heartbeat.is_set() or not self.leased or self._closed
            if heartbeat_over:
                break
            try:
                self._send(self._heartbeat_message())
            except Exception as exc:
                self.last_error = "heartbeat failed: {}".format(exc)
                break

    # -- movement ------------------------------------------------------
    def start_jog(self, direction, speed=1.0):
        if direction not in protocol.DIRECTIONS:
            raise ValueError("unknown direction: {}".format(direction))
        with self._lock:
            self._jog_direction = direction
            self._jog_speed = speed
            self._jog_stop.clear()
            if self._jog_thread is None or not self._jog_thread.is_alive():
                self._jog_thread = threading.Thread(target=self._jog_loop, name="roboparty-jog", daemon=True)
                self._jog_thread.start()

    def stop_jog(self):
        with self._lock:
            self._jog_direction = None
            self._jog_stop.set()

    def _jog_loop(self):
        while not self._jog_stop.is_set() and not self._closed:
            with self._lock:
                direction, speed = self._jog_direction, self._jog_speed
            if direction:
                try:
                    if not self.leased:
                        # The server drops control 500ms after the last frame, so
                        # a held key has to take the lease back before it moves.
                        self.acquire()
                    self.send_control(direction, speed)
                except CliError as exc:
                    # Keep the direction: the next attempt re-acquires or fails
                    # again, and the TUI keeps showing the reason.
                    self.last_error = "control failed: {}".format(exc)
                    self._jog_stop.wait(LEASE_RETRY_INTERVAL)
                    continue
                except Exception as exc:
                    self.last_error = "control failed: {}".format(exc)
                    break
            self._jog_stop.wait(INPUT_INTERVAL)
        try:
            self.send_control("stop")
        except Exception:
            pass

    def move(self, direction, duration, speed=1.0):
        if duration <= 0:
            raise ValueError("duration must be positive")
        if not self.leased:
            self.acquire()
        self.start_jog(direction, speed)
        try:
            time.sleep(duration)
        finally:
            self.stop_jog()
            if self._jog_thread and self._jog_thread.is_alive():
                self._jog_thread.join(timeout=0.5)

    # -- safety and policy --------------------------------------------
    def stop(self, clear=False):
        request_id = secrets.token_hex(8)
        if self.config.transport == "json":
            message = protocol.json_stop("clear" if clear else "request", request_id)
        else:
            message = protocol.proto_stop(self.config, self.transport.next_sequence(),
                                          "clear" if clear else "request", request_id)
        self._send(message)
        response = self.recv_until(
            lambda msg: msg.get("type") in ("stop", "stop_ack")
            and msg.get("request_id", request_id) == request_id,
            timeout=2.0,
        )
        self.stop_latched = not clear and str(response.get("status", "")) in ("stopped", "failed")
        if clear:
            self.stop_latched = False
        if self.stop_latched:
            # A latched stop is never repaired silently, so stop wanting control.
            self.leased = False
            self.lease_requested = False
            self._stop_heartbeat.set()
        if str(response.get("status")) == "failed":
            raise server_error("STOP_FAILED", response.get("reason", "stop failed"))
        return response

    def clear_stop(self):
        return self.stop(clear=True)

    def policy(self, name, action):
        if self.config.transport != "proto":
            raise ProtoDependencyError("policy commands require --transport proto (binary /ws)")
        self._send(protocol.proto_policy(self.config, self.transport.next_sequence(), name, action))
        return self.recv_until(lambda msg: msg.get("type") == "policy_response", timeout=2.0)

    def reset(self):
        if self.config.transport != "proto":
            raise ProtoDependencyError("reset requires --transport proto and admin scope")
        self._send(protocol.proto_reset(self.config, self.transport.next_sequence()))
        return self.recv_until(lambda msg: msg.get("type") == "reset_response", timeout=2.0)

    # -- command dispatch ----------------------------------------------
    def dispatch(self, text, out=None):
        from .commands import dispatch_text
        return dispatch_text(self, text, out=out)
