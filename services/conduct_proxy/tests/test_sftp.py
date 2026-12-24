"""SFTP through the gateway (sftp_hosts; owner decision 2026-12-24): policy, read-only access and serving."""

import errno
import http.client
import json
import stat
import threading
from pathlib import Path

import pytest
import yaml

from conduct_proxy.policy import ConfigError, Policy
from conduct_proxy.server import Gate, Gateway, make_server
from conduct_proxy.sftp import ReadOnly, Session, SftpError, SftpUpstream, fingerprint, relative, stream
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


def test_login_comes_from_config_only(policy):
    login = policy.sftp_login(HOST)
    assert set(login) == {"username", "password", "host_key_sha256"} and login["username"] and login["password"]


def _cfg(**entry):
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    base = {"host": "sftp.example.gov", "port": 22, "source": "x", "username": "Public", "password": "p",
            "paths": ["/doc/"], "approved": "owner"}
    base.update(entry)
    cfg["sftp_hosts"] = [{k: v for k, v in base.items() if v is not None}]
    return cfg


@pytest.mark.parametrize("entry", [
    {"password": None}, {"username": ""}, {"approved": None}, {"source": None},
    {"host": "10.0.0.1"}, {"port": 0}, {"port": "22"},
    {"paths": []}, {"paths": ["doc/"]}, {"paths": ["/doc"]}, {"paths": ["/doc/../"]},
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

    def connect(host, ip, port, user, password, key):
        seen.update(host=host, ip=ip, port=port, user=user, key=key)
        return "session"

    up = SftpUpstream(connect=connect, resolve=lambda host, port: "203.0.113.5")
    assert up.session(HOST, 22, {"username": "u", "password": "p", "host_key_sha256": None}) == "session"
    assert seen == {"host": HOST, "ip": "203.0.113.5", "port": 22, "user": "u", "key": None}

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

    def session(self, host, port, login):
        self.logins.append((host, port, login["username"]))
        if self.error:
            raise self.error
        t = FakeTransport()
        self.transports.append(t)
        return Session(t, self.client, "AAAA")


DATA = b"0123456789" * 20_000  # 200 kB, several chunks


@pytest.fixture
def env():
    logs = []
    fake = FakeSftp({"doc/quarterly/cor/cordata.zip": DATA, "doc/quarterly/cor/corevent.zip": b"e"})
    gw = Gateway(Policy.from_file(CONFIG), upstream=object(), gate=Gate(lambda: None), log=logs.append,
                 sleep=lambda s: None, sftp=fake)
    srv = make_server(gw, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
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
    login = Policy.from_file(CONFIG).sftp_login(HOST)
    assert login["password"] not in json.dumps(logs)
    assert fake.logins == [(HOST, 22, login["username"])]


def test_refused_login_is_reported(env):
    port, fake, _ = env
    fake.error = SftpError(502, "sftp-login-refused", f"{HOST} refused the published login")
    status, headers, _ = call(port, DIR)
    assert status == 502 and headers["X-LC-Denied"] == "sftp-login-refused"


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
