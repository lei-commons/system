"""Read-only SFTP for the few official sources that publish their bulk files only over SFTP, with a login the
publisher gives everyone on its public download page (owner decision 2026-12-24, Florida's Division of
Corporations: "since it is publicly published FTP credentials, you can login through a script and download").

The login is never in a repository: the owner enters it on the admin page (Article 2.2), it is kept in Secret
Manager (lc_core.credentials), and the gateway reads it when a session starts (``SecretCredentials``, cached
briefly), only for a source the owner has approved (``Approvals``). With none set, the request is refused as
``sftp-credential-missing`` and the job waits. A refused login is tried three times in all, spaced, holding the
host's turn; then the gateway logs ``sftp-login-refused`` (the owner is alerted: infra/terraform/alerts.tf) and the
host gets the usual pause after an error.

The gateway itself makes the SFTP connection, exactly as it makes every HTTPS connection: jobs never reach port 22
and never hold the username or password. A job asks for ``sftp://<host>/<path>`` through ``/fetch`` like any other
target; the policy (``sftp_hosts`` in config/egress-allowlist.yaml) decides by host, port and path prefix, and the
gateway answers:

  GET  sftp://host/dir/          the directory listing, as JSON: [{"name", "size", "mtime", "dir"}]
  GET  sftp://host/dir/file.zip  the file, streamed (X-LC-Upstream-Length carries its size)
  HEAD sftp://host/dir/file.zip  the file's size only

Only three SFTP operations are ever used: list a directory, stat a file, open a file for reading. ``ReadOnly``
wraps the client so nothing else (put, remove, rename, mkdir, chmod, symlink) can be called, by mistake or
otherwise. A path is taken relative to the directory the login lands in, never above it.

The connection is pinned to the address the policy checked (as in upstream.py), so DNS rebinding can't send it
anywhere private. The server's host key is checked against ``host_key_sha256`` when the config gives one; until
then the gateway logs the key's fingerprint on each connection, to be pinned after the first run.

Two timeouts, per host in ``sftp_hosts`` (defaults below): ``connect_timeout_s`` for the TCP connection, the SSH
banner and handshake and the login, and ``operation_timeout_s`` for opening the SFTP subsystem and for each wait in a
listing, a stat or a read. When a step fails, the ``upstream-error`` reason names it and the seconds it took, e.g.
"list failed after 300 s: TimeoutError" (Florida, 2026-12-25: a bare "TimeoutError" said nothing of where). The steps
are connect, ssh handshake, host key, login, sftp open, list, stat and read.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import posixpath
import socket
import stat as stat_mode
import threading
import time

from .upstream import resolve_public

CONNECT_TIMEOUT_S = 60.0     # default connect_timeout_s: TCP, SSH handshake, login
OPERATION_TIMEOUT_S = 300.0  # default operation_timeout_s: opening SFTP, and each wait while listing or reading
CREDENTIAL_TTL_S = 60.0   # a credential the owner replaces is used within a minute
APPROVALS_TTL_S = 30.0
LOGIN_ATTEMPTS = 3
LOGIN_WAITS_S = (10, 30)  # between the attempts: within the host's turn, never faster than its pacing
CHUNK = 64 * 1024
# How many reads paramiko keeps in flight while streaming a file: enough for speed, little enough that a slow
# caller can't make the gateway (512 MiB) buffer a whole file.
MAX_IN_FLIGHT = 32


class SftpError(Exception):
    """The SFTP server refused, failed or couldn't be reached. ``status`` is the HTTP status the gateway answers."""

    def __init__(self, status: int, rule: str, reason: str):
        super().__init__(f"{status} {rule}: {reason}")
        self.status, self.rule, self.reason = status, rule, reason


def fingerprint(key_bytes: bytes) -> str:
    """OpenSSH's SHA256 fingerprint of a host key (base64, no padding)."""
    return base64.b64encode(hashlib.sha256(key_bytes).digest()).decode().rstrip("=")


def relative(path: str) -> str:
    """The URL path as a path under the login directory: no leading slash, no '..', no '.'. '' is the login
    directory itself."""
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise SftpError(403, "bad-path", "'..' is not allowed in an SFTP path")
    return posixpath.join(*parts) if parts else ""


class ReadOnly:
    """The only SFTP operations the gateway uses. Nothing that writes is reachable through this object. A failure
    other than "no such file" or "permission denied" (which the gateway answers as 404 and 403) comes back as an
    ``upstream-error`` naming the step (list, stat, read) and the seconds it took."""

    def __init__(self, client, clock=time.monotonic):
        self._client, self._clock = client, clock

    def _step(self, step: str, call, *args):
        started = self._clock()
        try:
            return call(*args)
        except SftpError:
            raise
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.EACCES):
                raise
            raise _failed(step, self._clock() - started, exc) from exc
        except Exception as exc:  # noqa: BLE001 - paramiko raises SSHException and EOFError too
            raise _failed(step, self._clock() - started, exc) from exc

    def listdir(self, path: str) -> list:
        return self._step("list", self._client.listdir_attr, path or ".")

    def stat(self, path: str):
        return self._step("stat", self._client.stat, path or ".")

    def open_read(self, path: str):
        return _Reading(self._step("read", self._client.open, path, "rb"), self._step)


class _Reading:
    """A file open for reading whose reads, like the open, name the step when they fail."""

    def __init__(self, handle, step):
        self._handle, self._run = handle, step

    def prefetch(self, size, max_concurrent_requests=None):
        prefetch = getattr(self._handle, "prefetch", None)
        if prefetch:
            self._run("read", prefetch, size, max_concurrent_requests)

    def read(self, n: int) -> bytes:
        return self._run("read", self._handle.read, n)

    def close(self):
        self._handle.close()


class Session:
    """One login: the transport, the read-only client and the server's key fingerprint. Close it when done."""

    def __init__(self, transport, client, key_fingerprint: str, banner: str = ""):
        self._transport, self.fs, self.key_fingerprint = transport, ReadOnly(client), key_fingerprint
        self.banner = " ".join((banner or "").split())[:80]  # the server's SSH version string, for the session event

    def close(self):
        try:
            self._transport.close()
        except Exception:  # noqa: BLE001 - closing a broken connection
            pass


def paramiko_connect(host: str, ip: str, port: int, username: str, password: str, host_key_sha256: str | None,
                     timeout: float = CONNECT_TIMEOUT_S, operation_timeout: float = OPERATION_TIMEOUT_S,
                     clock=time.monotonic) -> Session:
    """Log in with the published shared username and password over a socket to the checked address. ``timeout``
    bounds the connection, the SSH banner and handshake and the login; ``operation_timeout`` opening SFTP and each
    wait in a later listing or read. A failure at any step is an ``upstream-error`` naming that step."""
    import paramiko  # only the gateway image needs it

    step, started, transport = "connect", clock(), None

    def begin(name):
        nonlocal step, started
        step, started = name, clock()

    try:
        sock = socket.create_connection((ip, port), timeout)
        begin("ssh handshake")
        transport = paramiko.Transport(sock)
        transport.banner_timeout = transport.handshake_timeout = transport.auth_timeout = timeout
        transport.start_client(timeout=timeout)
        begin("host key")
        seen = fingerprint(transport.get_remote_server_key().asbytes())
        if host_key_sha256 and seen != host_key_sha256.removeprefix("SHA256:"):
            raise SftpError(502, "sftp-host-key-mismatch", f"{host} presented host key SHA256:{seen}, not the pinned one")
        begin("login")
        try:
            login(transport, username, password)
        except paramiko.AuthenticationException as exc:
            if "timeout" in str(exc).lower():  # no answer in time is not a refusal: no owner alert for it
                raise
            raise SftpError(502, "sftp-login-refused", f"{host} refused the published login") from exc
        begin("sftp open")
        client = within(transport, operation_timeout, lambda: open_sftp(transport, operation_timeout))
        return Session(transport, client, seen, getattr(transport, "remote_version", "") or "")
    except SftpError:
        if transport is not None:
            transport.close()
        raise
    except (OSError, EOFError, paramiko.SSHException) as exc:
        banner = (getattr(transport, "remote_version", "") or "") if transport is not None else ""
        if transport is not None:
            transport.close()
        raise _failed(step, clock() - started, exc, banner) from exc


def open_sftp(transport, timeout: float):
    """paramiko's SFTPClient.from_transport, with a timeout on opening the channel and on every read from it."""
    import paramiko

    channel = transport.open_session(timeout=timeout)
    channel.settimeout(timeout)
    channel.invoke_subsystem("sftp")
    return paramiko.SFTPClient(channel)


def within(transport, seconds: float, call):
    """``call()``, closing the transport if it takes longer than ``seconds``: some of paramiko's waits (the reply to
    the SFTP subsystem request) have no timeout of their own, and closing the transport ends them."""
    expired = threading.Event()

    def expire():
        expired.set()
        transport.close()

    timer = threading.Timer(seconds, expire)
    timer.daemon = True
    timer.start()
    try:
        out = call()
    except Exception as exc:
        if expired.is_set():
            raise TimeoutError(f"no answer within {seconds:g} s") from exc
        raise
    finally:
        timer.cancel()
    if expired.is_set():
        raise TimeoutError(f"no answer within {seconds:g} s")
    return out


def describe(exc: Exception, banner: str = "", step: str = "", seconds: float | None = None) -> str:
    """Why a connection failed, for the events: the step that failed and the seconds it took (when given), the
    error's type and message (paramiko's often say more, e.g. "Error reading SSH protocol banner"; a timeout's is
    often empty, so the step is what tells where), and the server's own banner if it sent one. None of these ever
    holds the login: it is never part of an error's text."""
    text = " ".join(str(exc).split())[:200]
    out = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    if step:
        out = f"{step} failed" + (f" after {seconds:.0f} s" if seconds is not None else "") + f": {out}"
    return out + (f" (server: {' '.join(banner.split())[:80]})" if banner else "")


def _failed(step: str, seconds: float, exc: Exception, banner: str = "") -> SftpError:
    return SftpError(502, "upstream-error", describe(exc, banner, step, seconds))


def login(transport, username: str, password: str) -> None:
    """Password login, or keyboard-interactive with the same password when that is all the server offers (many
    managed file-transfer servers do): every prompt that hides its answer gets the password, any other the
    username. Raises paramiko's AuthenticationException when the server refuses it."""
    import paramiko

    try:
        transport.auth_password(username, password)
    except paramiko.BadAuthenticationType as exc:
        if "keyboard-interactive" not in (exc.allowed_types or []):
            raise

        def answer(_title, _instructions, prompts):
            return [username if echo else password for _prompt, echo in prompts]
        transport.auth_interactive(username, answer)


class SecretCredentials:
    """The owner-entered credential for a source, from Secret Manager (lc_core.credentials), cached briefly.
    ``get`` returns None when none is set."""

    def __init__(self, read=None, clock=time.monotonic, ttl=CREDENTIAL_TTL_S):
        self._read, self._clock, self._ttl = read, clock, ttl
        self._cache, self._lock = {}, threading.Lock()

    def _reader(self):
        if self._read is None:
            import google.auth
            from lc_core.credentials import SecretStore

            _, project = google.auth.default()
            self._read = SecretStore(project).read
        return self._read

    def get(self, source: str):
        with self._lock:
            hit = self._cache.get(source)
            if hit and self._clock() < hit[0]:
                return hit[1]
        value = self._reader()(source)
        with self._lock:
            self._cache[source] = (self._clock() + self._ttl, value)
        return value

    def forget(self, source: str) -> None:
        with self._lock:
            self._cache.pop(source, None)


class Approvals:
    """Whether the owner has approved a source (the control bucket's source-approvals.json, as the jobs read it),
    cached briefly. Only an explicit approval counts; unreadable decisions raise, so the gateway fails closed."""

    def __init__(self, load=None, clock=time.monotonic, ttl=APPROVALS_TTL_S):
        self._load, self._clock, self._ttl = load, clock, ttl
        self._until, self._decisions, self._lock = 0.0, {}, threading.Lock()

    def approved(self, source: str) -> bool:
        with self._lock:
            if self._clock() >= self._until:
                if self._load is None:
                    from lc_core.approvals import load_decisions

                    self._load = load_decisions
                self._decisions = self._load() or {}
                self._until = self._clock() + self._ttl
            return (self._decisions.get(source) or {}).get("status") == "approved"


class SftpUpstream:
    """Opens SFTP sessions for the gateway, to the address the policy checked."""

    def __init__(self, connect=paramiko_connect, resolve=resolve_public):
        self._connect, self._resolve = connect, resolve

    def session(self, host: str, port: int, login: dict, timeouts: dict | None = None) -> Session:
        """``timeouts``: the host's ``connect_timeout_s`` and ``operation_timeout_s`` (policy.sftp_timeouts)."""
        timeouts = timeouts or {}
        ip = self._resolve(host, port)  # raises BlockedAddress for a non-public address
        return self._connect(host, ip, port, login["username"], login["password"], login.get("host_key_sha256"),
                             timeout=timeouts.get("connect_timeout_s", CONNECT_TIMEOUT_S),
                             operation_timeout=timeouts.get("operation_timeout_s", OPERATION_TIMEOUT_S))


def listing(fs: ReadOnly, path: str) -> bytes:
    """A directory as JSON: name, size, modification time (Unix seconds) and whether it is a directory."""
    entries = []
    for a in fs.listdir(path):
        entries.append({"name": a.filename, "size": a.st_size, "mtime": a.st_mtime,
                        "dir": bool(a.st_mode is not None and stat_mode.S_ISDIR(a.st_mode))})
    entries.sort(key=lambda e: e["name"])
    return json.dumps(entries).encode()


def file_size(fs: ReadOnly, path: str) -> int:
    a = fs.stat(path)
    if a.st_mode is not None and stat_mode.S_ISDIR(a.st_mode):
        raise SftpError(400, "bad-path", "a directory is listed with a path ending in '/'")
    return int(a.st_size)


def stream(fs: ReadOnly, path: str, size: int):
    """Yield the file's bytes in chunks, with a bounded read-ahead. A failed read raises SftpError naming "read"."""
    handle = fs.open_read(path)
    try:
        prefetch = getattr(handle, "prefetch", None)
        if prefetch:
            prefetch(size, max_concurrent_requests=MAX_IN_FLIGHT)
        while True:
            chunk = handle.read(CHUNK)
            if not chunk:
                return
            yield chunk
    finally:
        handle.close()
