import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lc_core.fetch import Denied, FetchError, Gateway


class FakeGateway(BaseHTTPRequestHandler):
    routes = {}
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        target = self.headers.get("X-LC-Target")
        type(self).seen.append(dict(self.headers))
        status, headers, body = self.routes.get(target, (404, {}, b""))
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def gw():
    FakeGateway.routes, FakeGateway.seen = {}, []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeGateway)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield Gateway(f"http://127.0.0.1:{srv.server_address[1]}", "job:test", token=lambda aud: "tok")
    srv.shutdown()
    srv.server_close()


def test_get_json_and_identity_headers(gw):
    FakeGateway.routes["https://api.gleif.org/x"] = (200, {}, b'{"ok": 1}')
    assert gw.get_json("https://api.gleif.org/x") == {"ok": 1}
    h = FakeGateway.seen[0]
    assert h["X-Serverless-Authorization"] == "Bearer tok" and h["X-LC-Actor"] == "job:test"
    assert "Authorization" not in h


def test_download_streams_to_a_file(gw):
    body = b"x" * (3 * 1024 * 1024 + 7)
    FakeGateway.routes["https://goldencopy.gleif.org/f.zip"] = (200, {}, body)
    out = io.BytesIO()
    assert gw.download("https://goldencopy.gleif.org/f.zip", out) == len(body) and out.getvalue() == body


def test_redirects_are_followed_through_the_gateway(gw):
    FakeGateway.routes["https://a.test/1"] = (302, {"Location": "/2"}, b"")
    FakeGateway.routes["https://a.test/2"] = (200, {}, b"[]")
    assert gw.get_json("https://a.test/1") == []
    assert [s["X-LC-Target"] for s in FakeGateway.seen] == ["https://a.test/1", "https://a.test/2"]


def test_redirect_to_a_denied_place_is_denied(gw):
    FakeGateway.routes["https://a.test/1"] = (302, {"Location": "https://a.test/login"}, b"")
    FakeGateway.routes["https://a.test/login"] = (403, {"X-LC-Denied": "denied-path"}, json.dumps({"reason": "login"}).encode())
    with pytest.raises(Denied) as exc:
        gw.get_json("https://a.test/1")
    assert exc.value.rule == "denied-path"


def test_paused_system_raises_denied(gw):
    FakeGateway.routes["https://a.test/x"] = (503, {"X-LC-Denied": "system-not-running"}, b'{"reason": "paused"}')
    with pytest.raises(Denied) as exc:
        gw.get_json("https://a.test/x")
    assert (exc.value.status, exc.value.rule) == (503, "system-not-running")


def test_a_failed_sftp_steps_trace_comes_with_the_refusal_and_only_its_known_fields(gw):
    answer = {"reason": "list failed after 300 s (timeout 300 s; last completed step: sftp open): TimeoutError",
              "trace": {"step": "list", "seconds": 300.2, "timeout": 300.0, "lastStep": "sftp open",
                        "other": "dropped", "lastStepTooLong": "x"}}
    FakeGateway.routes["sftp://a.test/doc/"] = (502, {"X-LC-Denied": "upstream-error"}, json.dumps(answer).encode())
    with pytest.raises(Denied) as exc:
        gw.get_json("sftp://a.test/doc/")
    assert exc.value.reason == answer["reason"]
    assert exc.value.trace == {"step": "list", "seconds": 300.2, "timeout": 300.0, "lastStep": "sftp open"}


def test_a_refusal_without_a_trace_has_an_empty_one(gw):
    FakeGateway.routes["https://a.test/x"] = (403, {"X-LC-Denied": "not-allowed"}, b'{"reason": "no", "trace": "bad"}')
    with pytest.raises(Denied) as exc:
        gw.get_json("https://a.test/x")
    assert exc.value.trace == {}


def test_redirect_loop_stops(gw):
    FakeGateway.routes["https://a.test/loop"] = (302, {"Location": "/loop"}, b"")
    with pytest.raises(FetchError, match="redirects"):
        gw.get_json("https://a.test/loop")


def test_target_errors_raise(gw):
    with pytest.raises(FetchError, match="404"):
        gw.get_json("https://a.test/missing")


def test_unreachable_gateway_raises():
    with pytest.raises(FetchError, match="unreachable"):
        Gateway("http://127.0.0.1:9", "job:t", token=lambda a: "t", timeout=2).get_json("https://a.test/")


@pytest.mark.parametrize("url", ["", "ftp://x", "not a url"])
def test_bad_gateway_url_refused(url):
    with pytest.raises(ValueError):
        Gateway(url, "job:t")


def test_busy_answers_are_retried_then_succeed(gw):
    waits = []
    calls = {"n": 0}

    gw._sleep, gw._waits = waits.append, (1, 2, 3)
    FakeGateway.routes["https://a.test/busy"] = (429, {"Retry-After": "2"}, b"")
    original = FakeGateway.do_GET

    def do_get(self):
        calls["n"] += 1
        if calls["n"] == 3:
            FakeGateway.routes["https://a.test/busy"] = (200, {}, b'{"ok": true}')
        original(self)

    FakeGateway.do_GET = do_get
    try:
        assert gw.get_json("https://a.test/busy") == {"ok": True}
    finally:
        FakeGateway.do_GET = original
    assert waits == [2, 2]  # Retry-After wins over a shorter backoff


def test_busy_answers_give_up_after_the_last_wait(gw):
    waits = []
    gw._sleep, gw._waits = waits.append, (1, 1)
    FakeGateway.routes["https://a.test/down"] = (503, {}, b"")
    with pytest.raises(FetchError, match="503"):
        gw.get_json("https://a.test/down")
    assert waits == [1, 1]


def test_the_gateways_own_pacing_is_retried_but_other_denials_are_not(gw):
    waits = []
    gw._sleep, gw._waits = waits.append, (1,)
    FakeGateway.routes["https://a.test/paced"] = (429, {"X-LC-Denied": "rate-limited", "Retry-After": "30"},
                                                  b'{"reason": "queue full"}')
    with pytest.raises(Denied):
        gw.get_json("https://a.test/paced")
    assert waits == [30]
    waits.clear()
    FakeGateway.routes["https://a.test/no"] = (403, {"X-LC-Denied": "not-allowed"}, b'{"reason": "no"}')
    with pytest.raises(Denied):
        gw.get_json("https://a.test/no")
    assert waits == []


def test_a_target_that_never_accepted_the_connection_is_retried_then_succeeds(gw):
    # The gateway answers 502 upstream-error "ConnectTimeout" when the target never accepted the connection: nothing
    # was sent, so it is retried like a busy answer (a source's first file of the day failed on its first try on
    # three days running and only the cycle's later retry round fetched it).
    waits = []
    calls = {"n": 0}
    gw._sleep, gw._waits = waits.append, (1, 2, 3)
    FakeGateway.routes["https://a.test/slow"] = (502, {"X-LC-Denied": "upstream-error"},
                                                 b'{"reason": "ConnectTimeout"}')
    original = FakeGateway.do_GET

    def do_get(self):
        calls["n"] += 1
        if calls["n"] == 3:
            FakeGateway.routes["https://a.test/slow"] = (200, {}, b'{"ok": true}')
        original(self)

    FakeGateway.do_GET = do_get
    try:
        assert gw.get_json("https://a.test/slow") == {"ok": True}
    finally:
        FakeGateway.do_GET = original
    assert waits == [1, 2]


def test_a_connect_timeout_gives_up_after_the_last_wait_as_the_gateways_refusal(gw):
    waits = []
    gw._sleep, gw._waits = waits.append, (1, 1)
    FakeGateway.routes["https://a.test/down"] = (502, {"X-LC-Denied": "upstream-error"},
                                                 b'{"reason": "ConnectTimeout"}')
    with pytest.raises(Denied) as err:
        gw.download("https://a.test/down", io.BytesIO())
    assert (err.value.rule, err.value.reason) == ("upstream-error", "ConnectTimeout")
    assert waits == [1, 1]


@pytest.mark.parametrize("reason", ["TimeoutError", "ConnectionResetError", "SSLError", ""])
def test_other_upstream_errors_are_not_retried(gw, reason):
    # An answer that timed out after the target accepted (a plain TimeoutError) may mean the request reached it:
    # only a connection never made is retried here.
    waits = []
    gw._sleep, gw._waits = waits.append, (1,)
    FakeGateway.routes["https://a.test/err"] = (502, {"X-LC-Denied": "upstream-error"},
                                                json.dumps({"reason": reason}).encode())
    with pytest.raises(Denied):
        gw.get_json("https://a.test/err")
    assert waits == []


def test_a_download_shorter_than_the_targets_declared_length_is_incomplete(gw):
    from lc_core.fetch import IncompleteDownload

    # the gateway's own header carries the target's length (its body is chunked, so Content-Length can't)
    FakeGateway.routes["https://opendata.example/res.csv"] = (200, {"X-LC-Upstream-Length": "5000"}, b"x" * 1000)
    with pytest.raises(IncompleteDownload, match="1000 of 5000 bytes"):
        gw.download("https://opendata.example/res.csv", io.BytesIO())
    FakeGateway.routes["https://opendata.example/ok.csv"] = (200, {"X-LC-Upstream-Length": "3"}, b"abc")
    assert gw.download("https://opendata.example/ok.csv", io.BytesIO()) == 3
