"""How jobs reach the internet: only through the conduct gateway.

Redirects are followed here, one hop at a time, each as a new request through
the gateway, so every hop is checked against the conduct policy. A refusal
raises Denied with the gateway's rule, and is never retried as something else.
Two of the gateway's answers are not refusals and are retried like busy
answers: its own pacing, and a target that never accepted the connection.
"""

from __future__ import annotations

import http.client
import json
import shutil
import time
import urllib.parse
import urllib.request

METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
MAX_REDIRECTS = 5
# Busy answers are retried: 429 and 502-504, whether from a target, from Cloud
# Run while the gateway starts or scales, or the gateway's own pacing
# (Article 2.4). Waits honour Retry-After, capped, with backoff.
RETRY_STATUSES = (429, 502, 503, 504)
RETRY_WAITS = (5, 15, 30, 60, 120)
MAX_RETRY_WAIT = 120
# The gateway's reason when the target never accepted the connection (conduct_proxy.upstream.ConnectTimeout): nothing
# was sent, so it is retried like a busy answer. A source that is down for longer still fails after the last wait,
# and its daily hold takes over. Any other upstream error (an answer that timed out, a broken transfer) is not.
CONNECT_TIMEOUT = "ConnectTimeout"
CHUNK = 1024 * 1024


class Denied(Exception):
    """The gateway refused the request. ``rule`` says which conduct rule applied. ``trace``: for a failed SFTP step,
    the step, its seconds, the timeout and the last step that completed (conduct_proxy.sftp.Trace), else empty."""

    def __init__(self, status: int, rule: str, reason: str, trace: dict | None = None):
        super().__init__(f"{status} {rule}: {reason}")
        self.status, self.rule, self.reason, self.trace = status, rule, reason, trace or {}


TRACE_FIELDS = {"step": str, "lastStep": str, "seconds": (int, float), "timeout": (int, float)}


def _trace(value) -> dict:
    """The gateway's step trace, kept small: only the known fields, short strings and numbers."""
    if not isinstance(value, dict):
        return {}
    return {k: (value[k][:60] if isinstance(value[k], str) else value[k]) for k, kind in TRACE_FIELDS.items()
            if isinstance(value.get(k), kind) and not isinstance(value.get(k), bool)}


class FetchError(Exception):
    """The target answered with an error (``status``), or could not be reached (``status`` None)."""

    def __init__(self, message: str = "", status: int = None):
        super().__init__(message)
        self.status = status


class _Busy(Exception):
    """A busy answer, to be retried; carries the error to raise if retries run out."""

    def __init__(self, error: Exception, retry_after):
        super().__init__(str(error))
        self.error, self.retry_after = error, retry_after


class IncompleteDownload(FetchError):
    """The server declared a length and less arrived, or the transfer broke off."""


def _seconds(value):
    try:
        return max(0, int(value)) if value else None
    except ValueError:
        return None


def metadata_token(audience: str) -> str:
    req = urllib.request.Request(f"{METADATA}?audience={urllib.parse.quote(audience, safe='')}", headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read().decode()


class Gateway:
    def __init__(self, url: str, actor: str, token=metadata_token, timeout: float = 3600, sleep=time.sleep,
                 waits=RETRY_WAITS):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("gateway URL must be http(s)://host")
        self._url, self._parts, self._actor = url.rstrip("/"), parts, actor
        self._token, self._timeout = token, timeout
        self._sleep, self._waits = sleep, waits

    def _connect(self):
        cls = http.client.HTTPSConnection if self._parts.scheme == "https" else http.client.HTTPConnection
        return cls(self._parts.hostname, self._parts.port, timeout=self._timeout)

    def open(self, target: str, method: str = "GET", headers: dict = None):
        """Return (connection, response) for ``target``, after following redirects and retrying busy answers."""
        for attempt, wait in enumerate((*self._waits, None)):
            try:
                return self._open(target, method, headers)
            except _Busy as busy:
                if wait is None:
                    raise busy.error from None
                self._sleep(min(max(wait, busy.retry_after or 0), MAX_RETRY_WAIT))

    def _open(self, target: str, method: str, headers: dict):
        for _ in range(MAX_REDIRECTS + 1):
            conn = self._connect()
            sent = {**(headers or {}), "X-LC-Target": target, "X-LC-Actor": self._actor,
                    "X-Serverless-Authorization": f"Bearer {self._token(self._url)}"}
            try:
                conn.request(method, "/fetch", headers=sent)
                resp = conn.getresponse()
            except OSError as exc:
                conn.close()
                raise FetchError(f"gateway unreachable: {type(exc).__name__}") from exc
            denied = resp.getheader("X-LC-Denied")
            retry_after = _seconds(resp.getheader("Retry-After"))
            if denied:
                try:
                    answer = json.loads(resp.read(4096) or b"{}")
                    reason, trace = answer.get("reason", ""), _trace(answer.get("trace"))
                except (ValueError, AttributeError):
                    reason, trace = "", {}
                conn.close()
                if denied == "rate-limited" or (denied == "upstream-error" and reason == CONNECT_TIMEOUT):
                    raise _Busy(Denied(resp.status, denied, reason, trace), retry_after)
                raise Denied(resp.status, denied, reason, trace)
            location = resp.getheader("Location")
            if 300 <= resp.status < 400 and location:
                conn.close()
                target = urllib.parse.urljoin(target, location)
                continue
            if resp.status in RETRY_STATUSES:
                conn.close()
                raise _Busy(FetchError(f"{target} answered {resp.status}", resp.status), retry_after)
            if resp.status >= 400:
                conn.close()
                raise FetchError(f"{target} answered {resp.status}", resp.status)
            return conn, resp
        raise FetchError(f"more than {MAX_REDIRECTS} redirects")

    def get_json(self, target: str, attempts: int = 3):
        """A JSON document; an answer that isn't JSON (cut short, an error page) is fetched again."""
        for attempt in range(1, attempts + 1):
            conn, resp = self.open(target, headers={"Accept": "application/json"})
            try:
                return json.loads(resp.read())
            except (ValueError, OSError) as exc:
                if attempt == attempts:
                    raise FetchError(f"{target} didn't answer with JSON after {attempts} tries ({type(exc).__name__})") from exc
                self._sleep(2 * attempt)
            finally:
                conn.close()

    def download(self, target: str, file) -> int:
        """Stream ``target`` into an open binary file. Returns the bytes written.

        Raises IncompleteDownload if the transfer ends before the length the server declared."""
        conn, resp = self.open(target)
        try:
            start = file.tell()
            # the gateway passes the target's declared length in its own header (its body is chunked)
            declared = resp.getheader("X-LC-Upstream-Length") or resp.getheader("Content-Length")
            encoded = (resp.getheader("Content-Encoding") or "identity").lower() != "identity"
            try:
                shutil.copyfileobj(resp, file, CHUNK)
            except (OSError, http.client.HTTPException) as exc:
                raise IncompleteDownload(f"{target}: the transfer broke off ({type(exc).__name__})") from exc
            written = file.tell() - start
            if declared and declared.isdigit() and not encoded and written != int(declared):
                raise IncompleteDownload(f"{target}: {written} of {declared} bytes arrived")
            return written
        finally:
            conn.close()