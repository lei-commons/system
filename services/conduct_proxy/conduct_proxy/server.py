"""HTTP front end of the gateway.

Callers send their request to /fetch with the destination in X-LC-Target:

    GET /fetch
    X-LC-Target: https://api.gleif.org/api/v1/lei-records/...
    X-LC-Actor: job:ingest-gleif

This is deliberately not a CONNECT proxy. CONNECT would tunnel TLS past the
policy, leaving only the host name visible. Here the gateway makes the outbound
TLS connection itself, so it sees the method, path and headers of every request
without needing an interception CA.

Redirects are returned to the caller, never followed, so each hop goes through
the policy as a new request.

An ``sftp://`` target (``sftp_hosts``: a publisher's own shared public login) is
fetched the same way: the gateway logs in and reads, read-only (sftp.py).
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin

from lc_core.control import SystemHalted, require_running

from .limits import ROBOTS_MAX_BYTES, HostPacer, RateLimiter, RobotsCache
from .policy import BROWSER, CRAWLER, SFTP, ConfigError, Decision, Policy
from .sftp import (LOGIN_ATTEMPTS, LOGIN_WAITS_S, Approvals, SecretCredentials, SftpError, SftpUpstream, Trace,
                   describe, file_size, listing, relative, stream)
from .upstream import BlockedAddress, Upstream

COMPONENT = "conduct-proxy"
MAX_BODY = 10 * 1024 * 1024
MAX_QUEUE_WAIT = 30.0
GATE_TTL = 30.0
CHUNK = 64 * 1024

# Only these response headers come back. Set-Cookie is absent by design.
# Content-Length is left out on purpose: bodies go back chunked, because Cloud Run
# caps an HTTP/1 response at 32 MiB unless it is chunked or streamed, and the
# GLEIF full file is 485 MB.
RETURN_HEADERS = (
    "content-type", "content-encoding", "content-range", "accept-ranges",
    "etag", "last-modified", "cache-control", "location", "retry-after", "content-disposition",
)


def _seconds(value):
    """A Retry-After header in seconds (the date form counts as none)."""
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None


class Gate:
    """Article 1.2: when the system is not running, nothing leaves. Fails closed."""

    def __init__(self, check=lambda: require_running(COMPONENT, allow_manual=True), clock=time.monotonic):
        self._check, self._clock = check, clock
        self._until, self._error = 0.0, None
        self._lock = threading.Lock()

    def blocked(self):
        """Return why traffic is blocked, or None when it may flow."""
        with self._lock:
            if self._clock() >= self._until:
                try:
                    self._check()
                    self._error = None
                except SystemHalted as exc:
                    self._error = str(exc)
                except Exception as exc:
                    self._error = f"control state check failed: {type(exc).__name__}"
                self._until = self._clock() + GATE_TTL
            return self._error


class Gateway:
    def __init__(self, policy: Policy, upstream=None, gate=None, log=None, sleep=time.sleep, sftp=None, credentials=None,
                 approvals=None):
        self.policy = policy
        self.upstream = upstream or Upstream(timeouts=policy.upstream_timeouts)
        self.sftp = sftp or SftpUpstream()
        self.credentials = credentials or SecretCredentials()  # the owner-entered logins (Secret Manager)
        self.approvals = approvals or Approvals()  # the owner's source approvals (control bucket)
        self.gate = gate or Gate()
        self.limiter = RateLimiter()
        self.pacer = HostPacer(sleep=sleep)
        self.robots = RobotsCache(self._get_robots)
        self.log = log or _log_stdout
        self.sleep = sleep

    def _get_robots(self, url):
        """Fetch robots.txt, following up to five redirects (RFC 9309) through the policy."""
        for _ in range(6):
            d = self.policy.evaluate("GET", url, {})
            if not d.allow:
                return 0, b""
            wait = self.limiter.reserve(d.host, self.policy.min_interval, MAX_QUEUE_WAIT)
            if wait is None:
                return 0, b""
            self.sleep(wait)
            conn, resp = self.upstream.open(d.scheme, d.host, d.port, "GET", d.target, d.headers)
            try:
                location = resp.getheader("location")
                if 300 <= resp.status < 400 and location:
                    url = urljoin(url, location)
                    continue
                return resp.status, resp.read(ROBOTS_MAX_BYTES)
            finally:
                conn.close()
        return 0, b""

    def finished(self, d: Decision, status: int, retry_after=None) -> None:
        """A paced request has finished (answered, streamed or failed): free the host and set its pause."""
        if self.policy.paced(d.profile):
            self.pacer.release(d.host, self.pacer.pause_after(self.policy.pacing_for(d.profile), status, _seconds(retry_after)))

    def pace(self, d: Decision):
        """Apply robots.txt and per-host pacing. Returns (status, rule, reason, retry_after)."""
        if d.profile in (CRAWLER, BROWSER) and not self.robots.allowed(d.scheme, d.host, d.target):
            return 403, "robots-disallowed", "robots.txt does not allow this path (Article 2.4)", None
        if not self.policy.rate_limited(d.profile):
            return None
        if self.policy.paced(d.profile):
            come_back = self.pacer.acquire(d.host, self.policy.pacing_for(d.profile)["max_queue_seconds"])
            if come_back is not None:
                return 429, "rate-limited", "waiting for this host's turn: one request at a time, at a person's pace", come_back
            return None
        interval = self.policy.min_interval
        if d.profile == CRAWLER:
            interval = max(interval, self.robots.crawl_delay(d.scheme, d.host))
        wait = self.limiter.reserve(d.host, interval, MAX_QUEUE_WAIT)
        if wait is None:
            return 429, "rate-limited", "per-host queue is full (Article 2.4)", int(MAX_QUEUE_WAIT)
        self.sleep(wait)
        return None


def _log_stdout(record: dict) -> None:
    print(json.dumps(record, sort_keys=True), file=sys.stdout, flush=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "lei-commons-conduct-proxy"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    gateway: Gateway = None

    def log_message(self, *args):  # structured records only; the default line includes the query
        pass

    def _record(self, d, status, rule, reason=None):
        """``reason``: given for an SFTP failure only (the step and its seconds), which the caller may never see."""
        record = {
            "ts": time.time(), "actor": (self.headers.get("X-LC-Actor") or "unknown")[:80],
            "method": self.command, "host": d.host if d else "", "path": d.log_path if d else "",
            "profile": d.profile if d else "", "allowed": rule == "allowed", "rule": rule, "status": status,
        }
        if reason:
            record["reason"] = reason
        self.gateway.log(record)

    def _refuse(self, status, rule, reason, d=None, retry_after=None, log_reason=False, trace=None):
        """``trace``: for a failed SFTP step, its name, seconds, timeout and the last step that completed."""
        answer = {"denied": True, "rule": rule, "reason": reason}
        if trace:
            answer["trace"] = trace
        body = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-LC-Denied", rule)
        self.send_header("Connection", "close")
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._record(d, status, rule, reason if log_reason else None)

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return None
        if not 0 <= length <= MAX_BODY:
            return None
        return self.rfile.read(length)

    def _handle(self):
        self.close_connection = True  # one request per connection: nothing to smuggle into
        if self.command == "GET" and self.path == "/health":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path != "/fetch":
            return self._refuse(403, "not-a-gateway-request", "use /fetch with X-LC-Target; CONNECT is not offered")

        gw = self.gateway
        halted = gw.gate.blocked()
        if halted:
            return self._refuse(503, "system-not-running", halted)

        client_headers = {k: v for k, v in self.headers.items() if not k.lower().startswith("x-lc-")}
        d = gw.policy.evaluate(self.command, self.headers.get("X-LC-Target", ""), client_headers,
                               browser=self.headers.get("X-LC-Browser") == "1")
        if not d.allow:
            return self._refuse(403, d.rule, d.reason, d)

        body = None
        if self.command == "POST":
            body = self._read_body()
            if body is None:
                return self._refuse(413, "bad-body", "POST needs a Content-Length within the limit", d)

        refused = gw.pace(d)
        if refused:
            status, rule, reason, retry = refused
            return self._refuse(status, rule, reason, d, retry)
        # From here this request holds the host's turn (paced hosts) until finished() below.
        if d.profile == SFTP:
            return self._sftp(d)
        try:
            conn, resp = gw.upstream.open(d.scheme, d.host, d.port, self.command, d.target, d.headers, body)
        except BlockedAddress as exc:
            gw.finished(d, 0)
            return self._refuse(403, "non-public-address", str(exc), d)
        except (OSError, http.client.HTTPException) as exc:
            gw.finished(d, 0)
            return self._refuse(502, "upstream-error", type(exc).__name__, d)

        try:
            self.send_response(resp.status)
            for name in RETURN_HEADERS:
                value = resp.getheader(name)
                if value is not None:
                    self.send_header(name, value)
            if d.profile == BROWSER:  # the site's own session cookies go back to the browser, one header each
                msg = getattr(resp, "msg", None)
                cookies = msg.get_all("set-cookie") if msg is not None and hasattr(msg, "get_all") else None
                for value in cookies or ([resp.getheader("set-cookie")] if resp.getheader("set-cookie") else []):
                    self.send_header("Set-Cookie", value)
            self.send_header("Connection", "close")
            if self.command == "HEAD":
                length = resp.getheader("content-length")
                if length is not None:
                    self.send_header("Content-Length", length)
                self.end_headers()
            else:
                # The target's declared length goes back in a header of our own (Content-Length can't: the body
                # is chunked), so the caller can check it; a transfer that ends short is cut, never closed
                # cleanly, so the caller sees a broken download and retries (cz-csu-res, 2026-12-06/07: files
                # cut at 17.5 and 76 MiB arrived as if complete).
                declared = resp.getheader("content-length")
                encoded = (resp.getheader("content-encoding") or "identity").lower() != "identity"
                expected = int(declared) if declared and declared.isdigit() and not encoded else None
                if expected is not None:
                    self.send_header("X-LC-Upstream-Length", str(expected))
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                relayed = 0
                while True:
                    chunk = resp.read(CHUNK)
                    if not chunk:
                        break
                    relayed += len(chunk)
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                if expected is not None and relayed != expected:
                    raise http.client.IncompleteRead(b"", expected - relayed)
                self.wfile.write(b"0\r\n\r\n")
            self._record(d, resp.status, "allowed")
        except (OSError, http.client.HTTPException):
            self.close_connection = True  # headers are already sent, so all we can do is cut it
            self._record(d, resp.status, "stream-failed")
        finally:
            conn.close()
            gw.finished(d, resp.status, resp.getheader("retry-after"))

    def _sftp_login(self, d: Decision, trace: Trace):
        """A session for an allowed sftp:// request, with the owner-entered credential: (session, None), or (None,
        (status, rule, reason)) to refuse with. A refused login is tried LOGIN_ATTEMPTS times in all, spaced, re-reading
        the credential each time (the owner may just have corrected it); then ``sftp-login-refused`` is logged for the
        owner's alert. The request holds the host's turn throughout, so this never goes faster than its pacing."""
        gw = self.gateway
        entry = gw.policy.sftp_entry(d.host)
        source, name = entry["source"], entry["credential"]
        try:
            if not gw.approvals.approved(source):
                return None, (403, "source-not-approved", f"source {source} isn't approved by the owner")
        except Exception as exc:  # noqa: BLE001 - fail closed
            return None, (503, "approvals-unreadable", f"the owner's approvals can't be read ({type(exc).__name__})")
        for attempt in range(1, LOGIN_ATTEMPTS + 1):
            try:
                login = gw.credentials.get(name)
            except Exception as exc:  # noqa: BLE001
                return None, (503, "credential-unreadable", f"the credential can't be read ({type(exc).__name__})")
            if not login:
                gw.log({"ts": time.time(), "event": "sftp-credential-missing", "source": source, "host": d.host})
                return None, (403, "sftp-credential-missing",
                              f"no credential is set for {source}: the owner sets it on the admin page (Data sources)")
            try:
                return gw.sftp.session(d.host, d.port, {"username": login.get("username", ""), "password": login.get("password", ""),
                                                        "host_key_sha256": entry["host_key_sha256"]},
                                       gw.policy.sftp_settings(d.host), trace), None
            except SftpError as exc:
                if exc.rule != "sftp-login-refused":
                    raise
                if attempt < LOGIN_ATTEMPTS:
                    gw.credentials.forget(name)
                    gw.sleep(LOGIN_WAITS_S[min(attempt, len(LOGIN_WAITS_S)) - 1])
        gw.log({"ts": time.time(), "event": "sftp-login-refused", "source": source, "host": d.host,
                "attempts": LOGIN_ATTEMPTS,
                "owner": "check the source's site and correct the SFTP credential on /admin (Data sources)"})
        return None, (502, "sftp-login-refused",
                      f"{d.host} refused the login {LOGIN_ATTEMPTS} times: the owner checks the source's site and corrects "
                      "the credential on the admin page")

    def _sftp(self, d: Decision):
        """Serve an allowed sftp:// request: a directory listing (JSON), a file's size (HEAD) or the file, streamed.
        Holds the host's turn until finished, like any paced request; the login is the owner's, from Secret Manager,
        never the caller's."""
        gw, session, status, sent = self.gateway, None, 0, False
        # Every step of the session, as sftp-step events (sftp.Trace): never the login, never file contents.
        trace = Trace(gw.log, d.host, every_mb=gw.policy.sftp_settings(d.host)["trace_every_mb"],
                      actor=(self.headers.get("X-LC-Actor") or "unknown")[:80])
        try:
            path = relative(d.target)
            try:
                session, refused = self._sftp_login(d, trace)
            except BlockedAddress as exc:
                status = 403
                return self._refuse(403, "non-public-address", str(exc), d)
            if refused:
                status = refused[0]
                return self._refuse(*refused, d)
            # The server's key, each connection, so it can be pinned (host_key_sha256) after the first run.
            gw.log({"ts": time.time(), "event": "sftp-session", "host": d.host, "hostKey": f"SHA256:{session.key_fingerprint}",
                    "server": session.banner,
                    "actor": (self.headers.get("X-LC-Actor") or "unknown")[:80]})
            if d.target.endswith("/"):
                body = listing(session.fs, path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                sent = True
                if self.command != "HEAD":
                    self.wfile.write(body)
            else:
                size = file_size(session.fs, path)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Connection", "close")
                if self.command == "HEAD":
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    sent = True
                else:
                    self.send_header("X-LC-Upstream-Length", str(size))
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    sent = True
                    relayed = 0
                    for chunk in stream(session.fs, path, size):
                        relayed += len(chunk)
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    if relayed != size:  # cut, never closed cleanly, so the caller sees a broken download
                        raise http.client.IncompleteRead(b"", size - relayed)
                    self.wfile.write(b"0\r\n\r\n")
            status = 200
            self._record(d, 200, "allowed")
        except SftpError as exc:  # its reason names the step that failed and the seconds it took
            status = exc.status
            if sent:
                self.close_connection = True
                self._record(d, 200, "stream-failed", exc.reason)
            else:
                self._refuse(exc.status, exc.rule, exc.reason, d, log_reason=exc.rule == "upstream-error", trace=exc.trace)
        except Exception as exc:  # noqa: BLE001 - paramiko raises IOError, EOFError and SSHException alike
            if sent:  # headers are already sent, so all we can do is cut it
                status = 200
                self.close_connection = True
                self._record(d, 200, "stream-failed", describe(exc))
            elif isinstance(exc, OSError) and exc.errno == errno.ENOENT:
                status = 404
                self._refuse(404, "sftp-not-found", "no such file or directory on the SFTP server", d)
            elif isinstance(exc, OSError) and exc.errno == errno.EACCES:
                status = 403
                self._refuse(403, "sftp-permission-denied", "the SFTP server doesn't allow reading this path", d)
            else:
                last = trace.last or "none"
                self._refuse(502, "upstream-error", f"{describe(exc)} (last completed step: {last})", d, log_reason=True,
                             trace={"lastStep": last})
        finally:
            if session is not None:
                session.close()
            gw.finished(d, status)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _handle
    do_OPTIONS = do_TRACE = do_CONNECT = _handle


def make_server(gateway: Gateway, address) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"gateway": gateway})
    return ThreadingHTTPServer(address, handler)


def main() -> int:
    approved = {s for s in os.environ.get("LC_APPROVED_KEY_SOURCES", "").split(",") if s}
    try:
        policy = Policy.from_file(os.environ.get("LC_EGRESS_CONFIG", "config/egress-allowlist.yaml"), approved)
    except ConfigError as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        return 1
    server = make_server(Gateway(policy), ("0.0.0.0", int(os.environ.get("PORT", "8080"))))
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
