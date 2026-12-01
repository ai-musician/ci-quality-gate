"""Tests for preflight.py. Local sockets and servers only, so they need no outside network."""

import http.server
import socket
import threading

import pytest

import preflight


def free_port():
    """A port nothing listens on: bind it, read the number, close it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def fake_vault():
    """A local server that answers /v1/sys/health with the status code the test sets."""
    status = {"code": 200}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status["code"] if self.path == "/v1/sys/health" else 404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield status, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


class TestDns:
    def test_localhost_resolves(self):
        ok, detail = preflight.check_dns("localhost")
        assert ok and "127.0.0.1" in detail

    def test_unknown_name_fails(self):
        ok, detail = preflight.check_dns("no-such-host.invalid")   # .invalid never resolves (RFC 2606)
        assert not ok and "cannot resolve" in detail


class TestPort:
    def test_listening_port_is_open(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            ok, detail = preflight.check_port("127.0.0.1", server.getsockname()[1])
        assert ok and "open" in detail

    def test_closed_port_is_refused(self):
        ok, detail = preflight.check_port("127.0.0.1", free_port())
        assert not ok and "refused" in detail


class TestPing:
    def test_missing_ping_is_reported_not_crashed(self, monkeypatch):
        def no_ping(*args, **kwargs):
            raise FileNotFoundError("ping")

        monkeypatch.setattr(preflight.subprocess, "run", no_ping)
        assert preflight.check_ping("localhost") == (False, "ping is not installed on this runner")


class TestVaultHealth:
    @pytest.mark.parametrize(
        "code,expected_ok,state",
        [
            (200, True, "active, unsealed"),
            (429, True, "standby"),
            (503, False, "SEALED"),
            (501, False, "not initialized"),
        ],
    )
    def test_status_codes(self, fake_vault, code, expected_ok, state):
        status, url = fake_vault
        status["code"] = code
        ok, detail = preflight.check_vault_health(url)
        assert ok is expected_ok and state in detail

    def test_no_server_fails(self):
        ok, detail = preflight.check_vault_health(f"http://127.0.0.1:{free_port()}")
        assert not ok and "no answer" in detail


class TestMain:
    """Exit code 0 lets the CI job continue; exit code 1 stops it."""

    @pytest.fixture(autouse=True)
    def fast(self, monkeypatch):
        monkeypatch.setattr(preflight, "RETRY_WAIT", 0)
        # a real ping takes ~2 s and doesn't exist in slim images; TestPing covers check_ping itself
        monkeypatch.setattr(preflight, "check_ping", lambda host: (True, "stubbed"))

    def run(self, monkeypatch, *args):
        monkeypatch.setattr("sys.argv", ["preflight.py", *args])
        try:
            preflight.main()
        except SystemExit as exc:
            return exc.code
        return 0                                             # returned normally: the job continues

    def test_failed_dns_stops_the_job(self, monkeypatch, capsys):
        assert self.run(monkeypatch, "--host", "no-such-host.invalid", "--port", "443") == 1
        out = capsys.readouterr().out
        checks = [line.split()[1] for line in out.splitlines() if line.startswith("  ")]
        assert checks == ["DNS"]                            # no address: the other checks are skipped

    def test_failed_ping_only_warns_when_optional(self, monkeypatch, capsys):
        monkeypatch.setattr(preflight, "check_ping", lambda host: (False, "100% packet loss"))  # overrides fast()
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = str(server.getsockname()[1])
            assert self.run(monkeypatch, "--host", "localhost", "--port", port, "--ping-optional") == 0
        assert "WARN  ping" in capsys.readouterr().out

    def test_optional_ping_is_tried_once(self, monkeypatch, capsys):
        calls = []
        monkeypatch.setattr(preflight, "check_ping", lambda host: calls.append(host) or (False, "100% packet loss"))
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = str(server.getsockname()[1])
            assert self.run(monkeypatch, "--host", "localhost", "--port", port, "--ping-optional") == 0
        assert len(calls) == 1

    def test_missing_ping_is_not_retried(self, monkeypatch, capsys):
        monkeypatch.setattr(preflight.shutil, "which", lambda name: None)
        monkeypatch.setattr(preflight, "check_ping", lambda host: (False, "ping is not installed on this runner"))
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = str(server.getsockname()[1])
            assert self.run(monkeypatch, "--host", "localhost", "--port", port, "--ping-optional") == 0
        out = capsys.readouterr().out
        assert "WARN  ping                 ping is not installed on this runner\n" in out   # no "(failed 3 times)"

    def test_sealed_vault_stops_the_job(self, monkeypatch, capsys, fake_vault):
        status, url = fake_vault
        status["code"] = 503
        port = url.rsplit(":", 1)[1]
        assert self.run(monkeypatch, "--host", "127.0.0.1", "--port", port, "--ping-optional",
                        "--vault-health", url) == 1
        assert "FAIL  Vault health" in capsys.readouterr().out
