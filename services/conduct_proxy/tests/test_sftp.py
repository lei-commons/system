"""SFTP through the gateway (sftp_hosts; owner decisions 2026-12-24): policy, read-only access, serving, and the
owner-entered credential read from Secret Manager (faked here: every login value in this file is made up)."""

import errno
import http.client
import json
import socket
import stat
import threading
import time
from pathlib import Path

import pytest
import yaml

from conduct_proxy.policy import ConfigError, Policy
from conduct_proxy.server import Gate, Gateway, make_server
from conduct_proxy.sftp import (Approvals, ReadOnly, SecretCredentials, Session, SftpError, SftpUpstream, Trace,
                                fingerprint, relative, stream)
from conduct_proxy.upstream import BlockedAddress

CONFIG = Path(__file__).resolve().parents[3] / "config" / "egress-allowlist.yaml"
HOST = "sftp.floridados.gov"
DIR = f"sftp://{HOST}/doc/quarterly/cor/"


@pytest.fixture
def policy():
    return Policy.from_file(CONFIG)


def ev(p, url, method="GET", headers=None):
    return p.evaluate(method, url, headers or {})


# ---- policy ----

def test_real_config_allows_reading_the_listed_directory(policy):
    d = ev(policy, DIR)
    assert d.allow and d.profile == "sftp" and d.port == 22 and d.target == "/doc/quarterly/cor/"
    f = ev(policy, DIR + "cordata.zip", "HEAD")
    assert f.allow and f.target == "/doc/quarterly/cor/cordata.zip" and f.headers == {}
    assert policy.paced("sftp")


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT"])
def test_sftp_is_read_only(policy, method):
    d = ev(policy, DIR + "cordata.zip", method)
    assert not d.allow and d.rule == "method-not-allowed"


@pytest.mark.parametrize("url, rule", [
    (f"sftp://{HOST}/doc/quarterly/fic/ficdata.zip", "sftp-path-not-allowed"),
    (f"sftp://{HOST}/", "sftp-path-not-allowed"),
    (f"sftp://{HOST}/doc/quarterly/cor/../../daily/x", "bad-path"),
    (f"sftp://{HOST}/doc/quarterly/cor/./x", "bad-path"),
    (f"sftp://{HOST}:2222/doc/quarterly/cor/", "bad-port"),
    (f"sftp://{HOST}/doc/quarterly/cor/?x=1", "bad-url"),
    (f"sftp://user:pw@{HOST}/doc/quarterly/cor/", "url-credentials"),
    ("sftp://example.org/doc/quarterly/cor/", "sftp-host-not-allowed"),
    ("sftp://93.184.216.34/doc/", "sftp-host-not-allowed"),
])
def test_sftp_targets_outside_policy_are_denied(policy, url, rule):
    d = ev(policy, url)
    assert not d.allow and d.rule == rule


def test_doubled_slashes_are_collapsed_before_the_prefix_check(policy):
    assert ev(policy, f"sftp://{HOST}//doc//quarterly/cor//cordata.zip").target == "/doc/quarterly/cor/cordata.zip"


def test_timeouts_and_trace_interval_come_from_config_with_defaults(policy):
    defaults = {"connect_timeout_s": 60.0, "operation_timeout_s": 300.0, "trace_every_mb": 64.0}
    assert policy.sftp_settings(HOST) == defaults
    assert Policy(_cfg()).sftp_settings("sftp.example.gov") == defaults
    p = Policy(_cfg(connect_timeout_s=20, operation_timeout_s=600, trace_every_mb=8))
    assert p.sftp_settings("sftp.example.gov") == {"connect_timeout_s": 20.0, "operation_timeout_s": 600.0,
                                                   "trace_every_mb": 8.0}


def test_config_names_the_credential_and_holds_no_value(policy):
    assert policy.sftp_entry(HOST) == {"source": "us-fl-dos", "credential": "us-fl-dos", "host_key_sha256": None}
    raw = CONFIG.read_text(encoding="utf-8").lower()
    assert "password:" not in raw and "username:" not in raw


def _cfg(**entry):
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    base = {"host": "sftp.example.gov", "port": 22, "source": "x", "credential": "x",
            "paths": ["/doc/"], "approved": "owner"}
    base.update(entry)
    cfg["sftp_hosts"] = [{k: v for k, v in base.items() if v is not None}]
    return cfg


@pytest.mark.parametrize("entry", [
    {"password": "made-up"}, {"username": "made-up"}, {"credential": None}, {"credential": "Not An Id"},
    {"approved": None}, {"source": None},
    {"host": "10.0.0.1"}, {"port": 0}, {"port": "22"},
    {"paths": []}, {"paths": ["doc/"]}, {"paths": ["/doc"]}, {"paths": ["/doc/../"]},
    {"connect_timeout_s": 0}, {"connect_timeout_s": "60"}, {"connect_timeout_s": True}, {"operation_timeout_s": 5000},
    {"connect_timeout_s": 200, "operation_timeout_s": 100}, {"trace_every_mb": 0}, {"trace_every_mb": 4096},
])
def test_bad_sftp_config_refuses_to_load(entry):
    with pytest.raises(ConfigError):
        Policy(_cfg(**entry))


# ---- read-only access ----

def test_read_only_wrapper_offers_no_writes():
    calls = []

    class Client:
        def __getattr__(self, name):
            def call(*a):
                calls.append(name)
                return []
            return call

    fs = ReadOnly(Client())
    fs.listdir("doc"), fs.stat("doc/x"), fs.open_read("doc/x")
    assert calls == ["listdir_attr", "stat", "open"]
    assert {n for n in dir(fs) if not n.startswith("_")} == {"listdir", "stat", "open_read"}


def test_relative_paths_stay_under_the_login_directory():
    assert relative("/doc/quarterly/cor/cordata.zip") == "doc/quarterly/cor/cordata.zip"
    assert relative("/") == ""
    with pytest.raises(SftpError):
        relative("/doc/../../etc/passwd")


def test_upstream_connects_to_the_checked_address():
    seen = {}

    def connect(host, ip, port, user, password, key, timeout, operation_timeout, trace):
        seen.update(host=host, ip=ip, port=port, user=user, key=key, timeouts=(timeout, operation_timeout))
        return "session"

    up = SftpUpstream(connect=connect, resolve=lambda host, port: "203.0.113.5")
    assert up.session(HOST, 22, {"username": "u", "password": "p", "host_key_sha256": None},
                      {"connect_timeout_s": 20.0, "operation_timeout_s": 400.0}) == "session"
    assert seen == {"host": HOST, "ip": "203.0.113.5", "port": 22, "user": "u", "key": None, "timeouts": (20.0, 400.0)}
    up.session(HOST, 22, {"username": "u", "password": "p"})
    assert seen["timeouts"] == (60.0, 300.0)  # the defaults

    def private(host, port):
        raise BlockedAddress(f"{host} resolves to non-public address 10.0.0.1")

    with pytest.raises(BlockedAddress):
        SftpUpstream(connect=connect, resolve=private).session(HOST, 22, {"username": "u", "password": "p"})


def test_fingerprint_is_openssh_style():
    assert fingerprint(b"key") == "LHDhK3oGRvkiefQnx7OOczTY5Tic/xZ6HcMOc/gmtoM"


def test_stream_bounds_read_ahead():
    class Handle:
        def __init__(self):
            self.data, self.prefetched, self.closed = b"x" * 100_000, None, False

        def prefetch(self, size, max_concurrent_requests=None):
            self.prefetched = (size, max_concurrent_requests)

        def read(self, n):
            out, self.data = self.data[:n], self.data[n:]
            return out

        def close(self):
            self.closed = True

    h = Handle()

    class Fs:
        def open_read(self, path):
            return h

    assert sum(len(c) for c in stream(Fs(), "f", 100_000)) == 100_000
    assert h.prefetched[0] == 100_000 and 0 < h.prefetched[1] <= 64 and h.closed


# ---- through the gateway ----

class Attr:
    def __init__(self, name, size, mode=stat.S_IFREG | 0o444, mtime=1_700_000_000):
        self.filename, self.st_size, self.st_mode, self.st_mtime = name, size, mode, mtime


class FakeFile:
    def __init__(self, data):
        self.data = data

    def read(self, n):
        out, self.data = self.data[:n], self.data[n:]
        return out

    def close(self):
        pass


class FakeClient:
    def __init__(self, files, short=0):
        self.files, self.short, self.calls = files, short, []

    def listdir_attr(self, path):
        self.calls.append(("list", path))
        prefix = path.rstrip("/") + "/"
        return [Attr(name[len(prefix):], len(data)) for name, data in self.files.items() if name.startswith(prefix)]

    def stat(self, path):
        self.calls.append(("stat", path))
        if path not in self.files:
            raise IOError(errno.ENOENT, "No such file")
        return Attr(path, len(self.files[path]))

    def open(self, path, mode):
        self.calls.append(("open", path, mode))
        return FakeFile(self.files[path][: len(self.files[path]) - self.short])


class FakeTransport:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeSftp:
    def __init__(self, files=None, error=None, short=0):
        self.client = FakeClient(files or {}, short)
        self.error, self.logins, self.transports = error, [], []
        self.refuse = 0  # how many logins to refuse before accepting

    def session(self, host, port, login, settings=None, trace=None):
        self.logins.append((host, port, login["username"], login["password"]))
        self.settings = settings
        if self.refuse:
            self.refuse -= 1
            raise SftpError(502, "sftp-login-refused", f"{host} refused the login")
        if self.error:
            raise self.error
        t = FakeTransport()
        self.transports.append(t)
        return Session(t, self.client, "AAAA", trace=trace)


DATA = b"0123456789" * 20_000  # 200 kB, several chunks


FAKE_LOGIN = {"username": "fake-user", "password": "fake-pass-not-real"}


class FakeSecrets:
    """Stands in for Secret Manager: {credential name: value or None}, counting reads."""

    def __init__(self, values):
        self.values, self.reads = values, []

    def __call__(self, name):
        self.reads.append(name)
        return self.values.get(name)


@pytest.fixture
def env():
    logs, sleeps = [], []
    fake = FakeSftp({"doc/quarterly/cor/cordata.zip": DATA, "doc/quarterly/cor/corevent.zip": b"e"})
    secrets = FakeSecrets({"us-fl-dos": dict(FAKE_LOGIN)})
    decisions = {"us-fl-dos": {"status": "approved"}}
    gw = Gateway(Policy.from_file(CONFIG), upstream=object(), gate=Gate(lambda: None), log=logs.append,
                 sleep=sleeps.append, sftp=fake, credentials=SecretCredentials(read=secrets),
                 approvals=Approvals(load=lambda: decisions, ttl=0))
    srv = make_server(gw, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    fake.secrets, fake.decisions, fake.sleeps, fake.gateway = secrets, decisions, sleeps, gw
    yield srv.server_address[1], fake, logs
    srv.shutdown()
    srv.server_close()


def call(port, target, method="GET"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request(method, "/fetch", headers={"X-LC-Target": target, "X-LC-Actor": "job:ingest-us-fl"})
    r = c.getresponse()
    out = r.status, dict(r.getheaders()), r.read()
    c.close()
    return out


def test_listing_comes_back_as_json(env):
    port, fake, logs = env
    status, headers, body = call(port, DIR)
    assert status == 200 and headers["Content-Type"] == "application/json"
    names = [e["name"] for e in json.loads(body)]
    assert names == ["cordata.zip", "corevent.zip"]
    assert fake.client.calls == [("list", "doc/quarterly/cor")]
    assert fake.transports[0].closed


def test_file_streams_with_its_length_and_releases_the_host(env):
    port, fake, logs = env
    status, headers, body = call(port, DIR + "cordata.zip")
    assert status == 200 and body == DATA and headers["X-LC-Upstream-Length"] == str(len(DATA))
    assert ("open", "doc/quarterly/cor/cordata.zip", "rb") in fake.client.calls
    # the host's turn was released: a second request is served at once, not refused as rate-limited
    assert call(port, DIR + "cordata.zip", "HEAD")[0] == 200
    allowed = [x for x in logs if x.get("rule") == "allowed"]
    assert len(allowed) == 2 and allowed[0]["profile"] == "sftp" and allowed[0]["path"] == "/doc/quarterly/cor/cordata.zip"


def test_head_gives_the_size_only(env):
    port, fake, _ = env
    status, headers, body = call(port, DIR + "cordata.zip", "HEAD")
    assert status == 200 and headers["Content-Length"] == str(len(DATA)) and body == b""
    assert not any(c[0] == "open" for c in fake.client.calls)


def test_missing_file_is_404(env):
    port, _, _ = env
    status, headers, _ = call(port, DIR + "nothing.zip")
    assert status == 404 and headers["X-LC-Denied"] == "sftp-not-found"


def test_session_event_names_the_host_key_and_never_the_login(env):
    port, fake, logs = env
    call(port, DIR)
    event = next(x for x in logs if x.get("event") == "sftp-session")
    assert event["hostKey"] == "SHA256:AAAA" and event["host"] == HOST
    assert FAKE_LOGIN["password"] not in json.dumps(logs) and FAKE_LOGIN["username"] not in json.dumps(logs)
    assert fake.logins == [(HOST, 22, FAKE_LOGIN["username"], FAKE_LOGIN["password"])]
    assert fake.secrets.reads == ["us-fl-dos"]


def test_no_credential_set_is_refused_clearly_before_any_login(env):
    port, fake, logs = env
    fake.secrets.values["us-fl-dos"] = None
    status, headers, body = call(port, DIR)
    assert status == 403 and headers["X-LC-Denied"] == "sftp-credential-missing"
    assert "admin page" in json.loads(body)["reason"]
    assert fake.logins == []
    assert {"event": "sftp-credential-missing", "source": "us-fl-dos", "host": HOST}.items() <= \
        next(x for x in logs if x.get("event") == "sftp-credential-missing").items()


def test_a_source_not_approved_is_refused_before_reading_the_credential(env):
    port, fake, _ = env
    fake.decisions["us-fl-dos"] = {"status": "pending"}
    status, headers, _ = call(port, DIR)
    assert status == 403 and headers["X-LC-Denied"] == "source-not-approved"
    assert fake.secrets.reads == [] and fake.logins == []


def test_unreadable_approvals_fail_closed():
    def broken():
        raise OSError("bucket unreachable")

    with pytest.raises(OSError):
        Approvals(load=broken).approved("us-fl-dos")


def test_a_refused_login_is_tried_three_times_then_reported_for_the_owner(env):
    port, fake, logs = env
    fake.refuse = 99
    status, headers, body = call(port, DIR)
    assert status == 502 and headers["X-LC-Denied"] == "sftp-login-refused"
    assert len(fake.logins) == 3 and fake.sleeps == [10, 30]  # spaced, within the host's turn
    assert fake.secrets.reads == ["us-fl-dos"] * 3  # re-read each time: the owner may just have corrected it
    event = next(x for x in logs if x.get("event") == "sftp-login-refused")
    assert event["source"] == "us-fl-dos" and event["host"] == HOST and event["attempts"] == 3
    assert "/admin" in event["owner"]
    assert FAKE_LOGIN["password"] not in json.dumps(logs)


def test_a_login_refused_once_then_accepted_goes_on(env):
    port, fake, logs = env
    fake.refuse = 1
    status, _, body = call(port, DIR)
    assert status == 200 and len(fake.logins) == 2 and fake.sleeps == [10]
    assert not any(x.get("event") == "sftp-login-refused" for x in logs)


def test_a_refused_login_gives_the_host_its_pause_after_an_error(env):
    port, fake, _ = env
    fake.refuse = 99
    call(port, DIR)
    ready_at = fake.gateway.pacer._ready_at[HOST] - time.monotonic()
    assert 100 < ready_at <= 120  # seconds_after_an_error: the host is left alone, never hammered


def test_credentials_are_cached_briefly_and_forgotten_on_request():
    secrets, now = FakeSecrets({"a": {"username": "u", "password": "p"}}), [0.0]
    c = SecretCredentials(read=secrets, clock=lambda: now[0], ttl=60)
    c.get("a"), c.get("a")
    assert secrets.reads == ["a"]
    now[0] = 61
    c.get("a")
    c.forget("a")
    c.get("a")
    assert secrets.reads == ["a", "a", "a"]


def test_non_public_address_is_refused(env):
    port, fake, _ = env
    fake.error = BlockedAddress(f"{HOST} resolves to non-public address 10.0.0.1")
    status, headers, _ = call(port, DIR)
    assert status == 403 and headers["X-LC-Denied"] == "non-public-address"


def test_a_short_transfer_is_cut_not_closed_cleanly(env):
    port, fake, logs = env
    fake.client.short = 10
    with pytest.raises(http.client.HTTPException):
        call(port, DIR + "cordata.zip")
    assert any(x.get("rule") == "stream-failed" for x in logs)


def test_writes_never_reach_the_server(env):
    port, fake, _ = env
    for method in ("PUT", "DELETE", "POST"):
        assert call(port, DIR + "cordata.zip", method)[0] == 403
    assert fake.logins == []


def test_a_failed_connection_says_which_step_failed_and_the_servers_banner():
    from conduct_proxy.sftp import describe
    paramiko = pytest.importorskip("paramiko")
    assert describe(paramiko.SSHException("Error reading SSH protocol banner")) == \
        "SSHException: Error reading SSH protocol banner"
    assert describe(paramiko.SSHException("Incompatible ssh peer (no acceptable kex algorithm)"), "SSH-2.0-Server 1.0") \
        == "SSHException: Incompatible ssh peer (no acceptable kex algorithm) (server: SSH-2.0-Server 1.0)"
    assert describe(OSError()) == "OSError"
    assert describe(TimeoutError(), step="list", seconds=300.4) == "list failed after 300 s: TimeoutError"


class InteractiveOnly:
    """A transport that refuses password logins and offers keyboard-interactive only."""
    offered = ["publickey", "keyboard-interactive"]

    def __init__(self):
        self.prompts_answered = None

    def auth_none(self, username):
        import paramiko
        raise paramiko.BadAuthenticationType("Bad authentication type", self.offered)

    def auth_password(self, username, password):
        import paramiko
        raise paramiko.BadAuthenticationType("Bad authentication type", ["publickey", "keyboard-interactive"])

    def auth_interactive(self, username, handler):
        self.prompts_answered = handler("", "", [("Username: ", True), ("Password: ", False)])


def test_keyboard_interactive_is_used_when_the_server_offers_only_that():
    from conduct_proxy.sftp import login
    pytest.importorskip("paramiko")
    t, info = InteractiveOnly(), {}
    login(t, FAKE_LOGIN["username"], FAKE_LOGIN["password"], info)
    assert t.prompts_answered == [FAKE_LOGIN["username"], FAKE_LOGIN["password"]]
    assert info == {"offered": ["publickey", "keyboard-interactive"], "method": "keyboard-interactive"}


def test_a_server_offering_neither_password_nor_interactive_refuses_the_login():
    from conduct_proxy.sftp import login
    paramiko = pytest.importorskip("paramiko")

    class KeysOnly(InteractiveOnly):
        offered = ["publickey"]

        def auth_password(self, username, password):
            raise paramiko.BadAuthenticationType("Bad authentication type", ["publickey"])
    with pytest.raises(paramiko.AuthenticationException):
        login(KeysOnly(), "u", "p")


# ---- every step traced; a failure names its step, seconds, timeout and the last step done (Florida, 2026-12-25) ----

class StepKey:
    def asbytes(self):
        return b"key"

    def get_name(self):
        return "ssh-ed25519"


class StepChannel:
    def __init__(self, transport):
        self.transport, self.timeout = transport, None

    def settimeout(self, seconds):
        self.timeout = seconds

    def invoke_subsystem(self, name):
        if self.transport.fail == "sftp open hangs":  # paramiko's wait for this reply has no timeout of its own
            self.transport.closed_event.wait(5)
            raise EOFError()


class StepClient:
    """SFTPClient stand-in: times out (paramiko raises socket.timeout() with no message) at the step it is told."""

    def __init__(self, channel):
        self.channel, self.fail = channel, channel.transport.fail

    def _maybe(self, step):
        if self.fail == step:
            raise socket.timeout()

    def listdir_attr(self, path):
        self._maybe("list")
        return [Attr("cordata.zip", 3)]

    def stat(self, path):
        self._maybe("stat")
        return Attr(path, 3)

    def open(self, path, mode):
        self._maybe("open file")
        test = self

        class Handle:
            def read(self, n):
                test._maybe("read")
                return b""

            def close(self):
                pass
        return Handle()


class StepTransport:
    """paramiko.Transport stand-in that fails at one step."""
    fail = None

    def __init__(self, sock):
        self.remote_version, self.closed_event, self.channel = "SSH-2.0-FakeServer", threading.Event(), None

    def start_client(self, timeout=None):
        self.start_timeout = timeout
        if self.fail == "ssh handshake":
            import paramiko
            raise paramiko.SSHException("Error reading SSH protocol banner")

    def get_remote_server_key(self):
        if self.fail == "host key":
            import paramiko
            raise paramiko.SSHException("No existing session")
        return StepKey()

    def auth_none(self, username):
        import paramiko
        raise paramiko.BadAuthenticationType("Bad authentication type", ["publickey", "password"])

    def auth_password(self, username, password):
        import paramiko
        if self.fail == "login":
            raise paramiko.AuthenticationException("Authentication timeout.")
        if self.fail == "login refused":
            raise paramiko.AuthenticationException("Authentication failed.")

    def open_session(self, timeout=None):
        if self.fail == "sftp open":
            raise socket.timeout()
        self.channel = StepChannel(self)
        return self.channel

    def close(self):
        self.closed_event.set()


class Ticks:
    """A clock that moves ``step`` seconds at every reading."""

    def __init__(self, step=61):
        self.now, self.step = -step, step

    def __call__(self):
        self.now += self.step
        return self.now


@pytest.fixture
def steps(monkeypatch):
    """paramiko_connect against StepTransport, tracing into ``steps.events`` with a clock that moves 61 s at every
    reading."""
    paramiko = pytest.importorskip("paramiko")
    from conduct_proxy import sftp as sftp_module

    made, events = [], []

    def transport(sock):
        t = StepTransport(sock)
        made.append(t)
        return t
    monkeypatch.setattr(paramiko, "Transport", transport)
    monkeypatch.setattr(paramiko, "SFTPClient", StepClient)
    monkeypatch.setattr(sftp_module.socket, "create_connection", lambda address, timeout: object())

    def connect(fail=None, operation_timeout=300.0, clock=None):
        StepTransport.fail = fail
        try:
            return sftp_module.paramiko_connect(
                HOST, "203.0.113.5", 22, FAKE_LOGIN["username"], FAKE_LOGIN["password"], None, timeout=60.0,
                operation_timeout=operation_timeout, trace=Trace(events.append, HOST, clock=clock or Ticks(), actor="job:x"))
        finally:
            StepTransport.fail = None
    connect.made, connect.events = made, events
    yield connect


def _no_login_in(text):
    assert FAKE_LOGIN["username"] not in text and FAKE_LOGIN["password"] not in text


def _steps(events):
    return [(e["step"], e["ok"]) for e in events if e.get("event") == "sftp-step"]


def test_every_step_of_a_good_session_is_traced(steps):
    session = steps()
    events = steps.events
    assert _steps(events) == [("connect", True), ("ssh handshake", True), ("host key", True), ("login", True),
                              ("sftp open", True)]
    by_step = {e["step"]: e for e in events}
    assert all(e["host"] == HOST and e["actor"] == "job:x" and e["seconds"] == 61 for e in events)
    assert [e["timeout"] for e in events] == [60.0, 60.0, 60.0, 60.0, 300.0]
    assert by_step["ssh handshake"]["server"] == "SSH-2.0-FakeServer"
    assert by_step["host key"]["keyType"] == "ssh-ed25519" and by_step["host key"]["hostKey"].startswith("SHA256:")
    assert by_step["login"]["offered"] == ["publickey", "password"] and by_step["login"]["method"] == "password"
    _no_login_in(json.dumps(events))

    session.fs.listdir("doc")
    session.fs.stat("doc/x")
    assert events[-2]["step"] == "list" and events[-2]["entries"] == 1 and events[-2]["timeout"] == 300.0
    assert events[-1]["step"] == "stat" and events[-1]["size"] == 3


@pytest.mark.parametrize("fail, step, last, detail", [
    ("ssh handshake", "ssh handshake", "connect",
     "SSHException: Error reading SSH protocol banner (server: SSH-2.0-FakeServer)"),
    ("host key", "host key", "ssh handshake", "SSHException: No existing session (server: SSH-2.0-FakeServer)"),
    ("login", "login", "host key", "AuthenticationException: Authentication timeout. (server: SSH-2.0-FakeServer)"),
])
def test_a_connection_failure_names_its_step_seconds_timeout_and_last_step(steps, fail, step, last, detail):
    with pytest.raises(SftpError) as caught:
        steps(fail)
    assert caught.value.rule == "upstream-error"  # a login that times out is not a refused login: no owner alert
    assert caught.value.reason == f"{step} failed after 61 s (timeout 60 s; last completed step: {last}): {detail}"
    assert caught.value.trace == {"step": step, "seconds": 61, "timeout": 60.0, "lastStep": last}
    failed = steps.events[-1]
    assert failed["step"] == step and failed["ok"] is False and failed["lastStep"] == last and failed["timeout"] == 60.0
    assert steps.made[-1].closed_event.is_set()
    _no_login_in(caught.value.reason + json.dumps(steps.events))


def test_a_sftp_open_timeout_names_the_operation_timeout(steps):
    with pytest.raises(SftpError) as caught:
        steps("sftp open")
    assert caught.value.reason == ("sftp open failed after 61 s (timeout 300 s; last completed step: login): "
                                   "TimeoutError (server: SSH-2.0-FakeServer)")


def test_a_tcp_connect_timeout_names_the_connect_step(steps, monkeypatch):
    from conduct_proxy import sftp as sftp_module

    def slow(address, timeout):
        raise socket.timeout("timed out")
    monkeypatch.setattr(sftp_module.socket, "create_connection", slow)
    with pytest.raises(SftpError) as caught:
        steps()
    assert caught.value.rule == "upstream-error"
    assert caught.value.reason == "connect failed after 61 s (timeout 60 s; last completed step: none): TimeoutError: timed out"
    assert _steps(steps.events) == [("connect", False)]


def test_a_refused_login_is_still_reported_as_refused_and_traced(steps):
    with pytest.raises(SftpError) as caught:
        steps("login refused")
    assert caught.value.rule == "sftp-login-refused"
    refused = steps.events[-1]
    assert (refused["step"], refused["ok"], refused["error"], refused["method"]) == ("login", False, "refused", "password")
    _no_login_in(caught.value.reason + json.dumps(steps.events))


def test_the_two_timeouts_go_where_they_belong(steps):
    session = steps()
    t = steps.made[-1]
    assert t.start_timeout == t.banner_timeout == t.handshake_timeout == t.auth_timeout == 60.0
    assert t.channel.timeout == 300.0  # every later wait on the SFTP channel: listing, stat, reads
    session.close()


def test_a_hanging_sftp_open_is_ended_at_the_operation_timeout(steps):
    started = time.monotonic()
    with pytest.raises(SftpError) as caught:
        steps("sftp open hangs", operation_timeout=0.2, clock=time.monotonic)
    assert time.monotonic() - started < 3
    assert caught.value.reason.startswith("sftp open failed after 0 s (timeout 0.2 s; last completed step: login): "
                                          "TimeoutError: no answer within 0.2 s")


def _fs(step, events, tick=300):
    class Failing:
        fail = step

    trace = Trace(events.append, HOST, clock=Ticks(tick))
    trace.last = "sftp open"
    return ReadOnly(StepClient(StepChannel(Failing())), trace, 300.0)


@pytest.mark.parametrize("step", ["list", "stat", "open file", "read"])
def test_an_operation_timeout_names_its_step(step):
    events = []
    fs = _fs(step, events)
    with pytest.raises(SftpError) as caught:
        if step == "list":
            fs.listdir("doc")
        elif step == "stat":
            fs.stat("doc/x")
        else:
            list(stream(fs, "doc/x", 3))
    last = "open file" if step == "read" else "sftp open"
    assert caught.value.rule == "upstream-error"
    assert caught.value.reason == f"{step} failed after 300 s (timeout 300 s; last completed step: {last}): TimeoutError"
    assert events[-1]["step"] == step and events[-1]["ok"] is False


def test_reads_are_traced_every_n_mib_with_bytes_and_throughput():
    events = []
    data = b"x" * 300_000

    class Client:
        def open(self, path, mode):
            return FakeFile(data)

    trace = Trace(events.append, HOST, clock=Ticks(1), every_mb=0.1)  # every 104,857 bytes
    fs = ReadOnly(Client(), trace, 300.0)
    assert sum(len(c) for c in stream(fs, "doc/x", len(data))) == len(data)
    reads = [e for e in events if e["step"] == "read"]
    assert [e["bytes"] for e in reads] == [131072, 262144, 300000]  # 64 KiB chunks: past 0.1 MiB, past 0.2 MiB, end
    assert reads[-1]["done"] is True and all(e["mbPerSecond"] > 0 for e in reads)
    assert all("xxx" not in json.dumps(e) for e in events)  # never file contents
    assert trace.last == "read (300000 bytes)"


def test_not_found_and_permission_denied_still_reach_the_gateway_as_such():
    class Client:
        def stat(self, path):
            raise IOError(errno.ENOENT, "No such file")

        def listdir_attr(self, path):
            raise IOError(errno.EACCES, "Permission denied")

    events = []
    with pytest.raises(OSError) as missing:
        ReadOnly(Client(), Trace(events.append)).stat("x")
    with pytest.raises(OSError) as denied:
        ReadOnly(Client()).listdir("x")
    assert missing.value.errno == errno.ENOENT and denied.value.errno == errno.EACCES
    assert events[-1]["step"] == "stat" and events[-1]["ok"] is False


def test_the_gateway_passes_the_hosts_settings(env):
    port, fake, _ = env
    call(port, DIR)
    assert fake.settings == {"connect_timeout_s": 60.0, "operation_timeout_s": 300.0, "trace_every_mb": 64.0}


def test_the_gateway_traces_a_listing_and_a_file(env):
    port, fake, logs = env
    call(port, DIR)
    call(port, DIR + "cordata.zip")
    traced = [x for x in logs if x.get("event") == "sftp-step"]
    assert [(e["step"], e["ok"]) for e in traced] == [("list", True), ("stat", True), ("open file", True),
                                                      ("read", True)]
    assert traced[0]["entries"] == 2 and traced[-1]["bytes"] == len(DATA) and traced[-1]["done"] is True
    assert all(e["host"] == HOST and e["actor"] == "job:ingest-us-fl" for e in traced)
    _no_login_in(json.dumps(logs))


def test_a_listing_timeout_comes_back_naming_the_step_with_its_trace(env):
    port, fake, logs = env

    def slow(path):
        raise socket.timeout()
    fake.client.listdir_attr = slow
    status, headers, body = call(port, DIR)
    answer = json.loads(body)
    assert status == 502 and headers["X-LC-Denied"] == "upstream-error"
    assert answer["reason"].startswith("list failed after ")
    assert answer["reason"].endswith(" s (timeout 300 s; last completed step: none): TimeoutError")
    assert answer["trace"]["step"] == "list" and answer["trace"]["timeout"] == 300.0
    assert answer["trace"]["lastStep"] == "none"  # the fake session has no connection steps
    assert next(x for x in logs if x.get("rule") == "upstream-error")["reason"] == answer["reason"]
    assert next(x for x in logs if x.get("event") == "sftp-step")["ok"] is False
    _no_login_in(json.dumps(logs))


def test_a_read_timeout_mid_file_is_logged_with_its_step(env):
    port, fake, logs = env

    class Stalls(FakeFile):
        def read(self, n):
            if len(self.data) < len(DATA):
                raise socket.timeout()
            return super().read(n)
    fake.client.open = lambda path, mode: Stalls(DATA)
    with pytest.raises(http.client.HTTPException):
        call(port, DIR + "cordata.zip")
    failed = next(x for x in logs if x.get("rule") == "stream-failed")
    assert failed["reason"].startswith("read failed after ") and failed["reason"].endswith(": TimeoutError")
    assert "last completed step: open file" in failed["reason"]
    step = [x for x in logs if x.get("event") == "sftp-step"][-1]
    assert step["step"] == "read" and step["ok"] is False and step["bytes"] == 65536
