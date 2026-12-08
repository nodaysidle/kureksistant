"""HTTP also binds a Tailscale IP that appears after the daemon started."""
import pytest

import kurek_daemon as daemon

TS_IP = "100.101.102.103"


class _Ticks:  # stop_event stand-in: wait() returns False n times, then True
    def __init__(self, n):
        self.left = n

    def wait(self, _t):
        self.left -= 1
        return self.left < 0


@pytest.fixture
def tailscale(monkeypatch):
    monkeypatch.setattr(daemon, "require_strong_remote_token_for_bind", lambda: None)
    monkeypatch.setattr(daemon, "detect_tailscale_ipv4", lambda: TS_IP)


def test_rebind_binds_http_once(monkeypatch, tailscale):
    http = []
    monkeypatch.setattr(daemon, "_start_http_server", lambda h, p: http.append((h, p)))
    bound = {"127.0.0.1"}
    daemon._tailscale_rebind_loop(18793, bound, _Ticks(3))
    assert http == [(TS_IP, 18793)]
    assert bound == {"127.0.0.1", TS_IP}


def test_rebind_retries_a_busy_address(monkeypatch, tailscale):
    attempts = []

    def start(h, p):
        attempts.append((h, p))
        if len(attempts) == 1:
            raise OSError("busy")

    monkeypatch.setattr(daemon, "_start_http_server", start)
    bound = {"127.0.0.1"}
    daemon._tailscale_rebind_loop(18793, bound, _Ticks(3))
    assert len(attempts) == 2
    assert TS_IP in bound
