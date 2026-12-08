import queue

from roboparty_cli.config import Config
from roboparty_cli import session as session_module


class FakeTransport:
    def __init__(self, config, verify_identity=True):
        self.sent = []
        self.responses = queue.Queue()
        self.closed = False

    def connect(self):
        return self

    def next_sequence(self):
        return len(self.sent) + 1

    def send_json(self, message):
        self.sent.append(message)
        if message["type"] == "lease.acquire":
            self.responses.put({"type": "lease", "status": "acquired"})
        elif message["type"] == "lease.release":
            self.responses.put({"type": "lease", "status": "released"})

    def send_bytes(self, message):
        self.sent.append(message)

    def recv(self, timeout=None):
        try:
            return self.responses.get(timeout=0.2 if timeout is None else timeout)
        except queue.Empty:
            raise TimeoutError

    def close(self):
        self.closed = True


def test_session_lease_control_button_and_release(monkeypatch):
    monkeypatch.setattr(session_module, "Transport", FakeTransport)
    session = session_module.Session(Config()).open()
    session.acquire()
    assert session.leased is True
    session.send_control("forward")
    session.press_button("x", hold=0)
    session.release(wait=False)
    assert session.leased is False
    types = [message.get("type") if isinstance(message, dict) else "binary"
             for message in session.transport.sent]
    assert types.count("lease.acquire") == 1
    assert "control" in types
    assert types.count("lease.release") == 1
    session.close()
    assert session.transport.closed is True
