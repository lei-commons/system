"""Conduct policy: decides whether one outbound request may leave.

Pure logic with no network access, so every rule can be tested directly.
Anything not positively allowed is denied, and a config that would weaken
Article 2 refuses to load rather than running with the weaker setting.

The profile comes from the target host, never from the caller:

  model      Vertex AI hosts. POST, credentials allowed.
  owner-key  Registry APIs needing an owner-entered credential. Denied outright
             until the owner has approved that source.
  registry   Open official sources. GET/HEAD, no credentials.
  browser    Open official sources whose data is offered only through a web page or form (no login,
             no CAPTCHA), fetched by a real browser (lc_browser). Approved by the owner per host and
             source. GET/HEAD/POST, the site's own session cookies both ways, no credentials,
             robots.txt, login paths refused, an honest User-Agent naming lei-commons.
  crawler    Any other public host. GET/HEAD, no credentials, robots.txt.
  sftp       Official sources that publish bulk files only over SFTP, with a login the publisher gives everyone
             on its public download page (``sftp_hosts``; owner decision 2026-12-24). Target ``sftp://host/path``,
             GET (a file, or a directory's listing when the path ends in '/') and HEAD only, within the
             configured path prefixes. The gateway logs in itself (sftp.py) with the credential the owner
             entered on the admin page, read from Secret Manager (lc_core.credentials); config names only which
             credential, never a value, and the caller never sends or holds one.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

import yaml

MODEL, OWNER_KEY, REGISTRY, BROWSER, CRAWLER, SFTP = "model", "owner-key", "registry", "browser", "crawler", "sftp"

ARTICLE_MAX_RPS = 1  # Article 2.4: at most one request per second per host.

CREDENTIAL_HEADERS = {"authorization", "proxy-authorization", "x-api-key", "api-key", "x-auth-token"}

# Only these request headers are forwarded. Cookies are absent by design.
FORWARD_HEADERS = {
    "accept", "accept-encoding", "accept-language", "if-modified-since",
    "if-none-match", "range", "content-type",
}

# A browser (browser profile) also sends the site's own cookies and the page's origin; the response's
# cookies go back to it (server.py). Never credentials.
BROWSER_HEADERS = {"cookie", "referer", "origin"}
BROWSER_UA_TOKEN = "lei-commons-browser"

# A floor that config can add to but never remove.
BUILTIN_DENY_PATHS = (
    r"(?i)/(log-?in|log-?on|sign-?in|sign-?on|sign-?up|register|registration"
    r"|auth|oauth2?|sso|saml|password|passwd|forgot|session|my-?account)(/|$)",
)

CREDENTIAL_QUERY = re.compile(
    r"(?i)(^|&)(api[_-]?key|apikey|access[_-]?token|auth[_-]?token|token|password|passwd|secret)=")


class ConfigError(Exception):
    """The policy config is missing or would weaken Article 2."""


@dataclass(frozen=True)
class Decision:
    allow: bool
    rule: str
    reason: str
    profile: str = ""
    scheme: str = ""
    host: str = ""
    port: int = 0
    target: str = ""      # path and query, as sent upstream
    log_path: str = ""    # path only: queries can carry credentials
    headers: dict = field(default_factory=dict)


def _deny(rule: str, reason: str, **kw) -> Decision:
    return Decision(False, rule, reason, **kw)


def normalise_path(path: str) -> str:
    """Reduce a path to what deny rules should see.

    Undoes percent-encoding (twice, for double encoding), drops ``;params``
    and file extensions, and collapses slashes, so that /%6cogin, /login;a=1,
    //login and /login.php all read as /login.
    """
    p = unquote(unquote(path)).replace("\\", "/")
    segments = []
    for seg in p.split("/"):
        seg = seg.split(";", 1)[0]
        if "." in seg.strip("."):
            seg = seg.split(".", 1)[0]
        if seg:
            segments.append(seg)
    return "/" + "/".join(segments)


PACING_LIMITS = {  # name: (lowest, highest)
    "min_seconds_between_requests": (1, 600),
    "extra_random_seconds": (0, 600),
    "seconds_after_an_error": (0, 3600),
    "max_queue_seconds": (30, 3000),  # under Cloud Run's 3600 s request limit
}


def _pacing(cfg, min_interval: float) -> dict:
    """The ``pacing`` section, checked: every number present and in range, one request at a time, and never
    faster than Article 2.4 allows."""
    if not isinstance(cfg, dict):
        raise ConfigError("egress config needs a pacing section (a person's pace per host)")
    if cfg.get("one_request_at_a_time") is not True:
        raise ConfigError("pacing.one_request_at_a_time must be true")
    out = {"one_request_at_a_time": True}
    for name, (low, high) in PACING_LIMITS.items():
        value = cfg.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise ConfigError(f"pacing.{name} must be a number from {low} to {high}")
        out[name] = float(value)
    if out["min_seconds_between_requests"] < min_interval:
        raise ConfigError("pacing.min_seconds_between_requests can't be faster than max_rps_per_host (Article 2.4)")
    return out


def _browser(cfg: dict, min_interval: float):
    """``browser_hosts`` (host: source, each with the owner's approval noted) and ``browser_policy``."""
    hosts = {}
    for entry in cfg.get("browser_hosts") or []:
        if not isinstance(entry, dict) or not entry.get("host") or not entry.get("source") or not entry.get("approved"):
            raise ConfigError("each browser host needs host, source and approved (the owner's approval)")
        hosts[str(entry["host"]).lower()] = str(entry["source"])
    policy = cfg.get("browser_policy")
    if hosts and not isinstance(policy, dict):
        raise ConfigError("browser hosts need a browser_policy")
    if not hosts:
        return {}, None, None
    if policy.get("honour_robots_txt") is not True:
        raise ConfigError("browser_policy must honour robots.txt (Article 2.4)")
    ua = str(policy.get("user_agent", ""))
    if BROWSER_UA_TOKEN not in ua or "+http" not in ua:
        raise ConfigError(f"browser_policy.user_agent must name {BROWSER_UA_TOKEN} and a URL about us")
    return hosts, _pacing(policy.get("pacing"), min_interval), ua


SOURCE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")

# An SFTP host's optional settings: (default, lowest, highest). connect_timeout_s (seconds) bounds the TCP
# connection, the SSH handshake and the login; operation_timeout_s opening SFTP and each wait in a listing or read.
# Both stay well under the gateway's request limit (3600 s) and the jobs' gateway client (lc_core.fetch, 3600 s).
# trace_every_mb: while a file is read, a trace event every so many MiB (sftp.Trace).
SFTP_SETTINGS = {"connect_timeout_s": (60, 5, 300), "operation_timeout_s": (300, 30, 1200), "trace_every_mb": (64, 1, 1024)}


def _sftp_hosts(raw) -> dict:
    """``sftp_hosts``: host -> its limits. Each entry names the source, the owner's approval, the port, the path
    prefixes (directories) that may be read and the credential to log in with: a name (the source's credential in
    Secret Manager, entered by the owner on the admin page), never a value. A username or password in config is
    refused: credentials never live in a repository (owner decision 2026-12-24). ``connect_timeout_s``,
    ``operation_timeout_s`` and ``trace_every_mb`` are optional (SFTP_SETTINGS)."""
    hosts = {}
    for entry in raw or []:
        if not isinstance(entry, dict):
            raise ConfigError("each sftp host must be a mapping")
        host = str(entry.get("host") or "").lower().rstrip(".")
        values = sorted({"username", "password", "user", "passwd", "key", "secret", "login"} & set(entry))
        if values:
            raise ConfigError(f"sftp host {host or '?'}: {values[0]} in config; a credential is entered on the admin page "
                              "and kept in Secret Manager, never in a repository")
        for name in ("source", "approved"):
            if not isinstance(entry.get(name), str) or not entry[name].strip():
                raise ConfigError(f"sftp host {host or '?'} needs {name} (the owner's approval)")
        if not isinstance(entry.get("credential"), str) or not SOURCE_ID.fullmatch(entry["credential"]):
            raise ConfigError(f"sftp host {host or '?'} needs credential: the source id whose credential it logs in with")
        if not host or _is_ip_literal(host):
            raise ConfigError("each sftp host needs a host name (not an IP address)")
        port = entry.get("port", 22)
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise ConfigError(f"sftp host {host}: port must be a number from 1 to 65535")
        paths = entry.get("paths")
        if not isinstance(paths, list) or not paths or not all(
                isinstance(p, str) and p.startswith("/") and p.endswith("/") and ".." not in p.split("/") for p in paths):
            raise ConfigError(f"sftp host {host}: paths must list directories, each starting and ending with '/'")
        key = entry.get("host_key_sha256")
        if key is not None and not isinstance(key, str):
            raise ConfigError(f"sftp host {host}: host_key_sha256 must be a fingerprint or empty")
        if host in hosts:
            raise ConfigError(f"sftp host {host} is listed twice")
        settings = {}
        for name, (default, low, high) in SFTP_SETTINGS.items():
            value = entry.get(name, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                raise ConfigError(f"sftp host {host}: {name} must be a number from {low} to {high}")
            settings[name] = float(value)
        if settings["connect_timeout_s"] > settings["operation_timeout_s"]:
            raise ConfigError(f"sftp host {host}: connect_timeout_s can't be longer than operation_timeout_s")
        hosts[host] = {"source": str(entry["source"]), "port": port, "paths": tuple(paths),
                       "credential": entry["credential"], "host_key_sha256": key or None, "settings": settings}
    return hosts


UPSTREAM_TIMEOUT_MAX_S = 600


def _upstream_timeouts(raw, hosts: set) -> dict:
    """``upstream_timeouts``: host -> seconds the gateway waits for a slow official site (default 30), for hosts
    already allowed, at most UPSTREAM_TIMEOUT_MAX_S."""
    out = {}
    for host, seconds in (raw or {}).items():
        host = str(host).lower()
        if host not in hosts:
            raise ConfigError(f"upstream_timeouts names {host}, which isn't a registry or browser host")
        if not isinstance(seconds, (int, float)) or not 30 <= seconds <= UPSTREAM_TIMEOUT_MAX_S:
            raise ConfigError(f"upstream_timeouts for {host} must be 30 to {UPSTREAM_TIMEOUT_MAX_S} seconds")
        out[host] = float(seconds)
    return out


class Policy:
    def __init__(self, cfg: dict, approved_sources: frozenset = frozenset()):
        try:
            self.registry = {h.lower() for h in cfg["registry_hosts"]}
            self.model = {h.lower() for h in cfg["model_hosts"]}
            self.owner_key = {e["host"].lower(): e["source"] for e in cfg["owner_key_hosts"]}
            crawler = cfg["crawler_policy"]
            self.methods = {m.upper() for m in crawler["methods"]}
            self.max_rps = crawler["max_rps_per_host"]
            self.user_agent = crawler["user_agent"]
            deny = list(crawler.get("deny_paths_matching", []))
            honour, cookies, auth = (crawler["honour_robots_txt"], crawler["send_cookies"],
                                     crawler["send_auth_headers"])
        except (KeyError, TypeError, AttributeError) as exc:
            raise ConfigError(f"egress config incomplete: {exc!r}") from exc
        if not self.methods or not self.methods <= {"GET", "HEAD"}:
            raise ConfigError("crawler methods must be GET and/or HEAD (Article 2)")
        if not 0 < self.max_rps <= ARTICLE_MAX_RPS:
            raise ConfigError("max_rps_per_host must be above 0 and at most 1 (Article 2.4)")
        if honour is not True or cookies is not False or auth is not False:
            raise ConfigError("crawler must honour robots.txt and send no cookies or auth (Article 2)")
        self.approved = frozenset(approved_sources)
        self.min_interval = 1.0 / self.max_rps
        self.pacing = _pacing(cfg.get("pacing"), self.min_interval)
        self.browser, self.browser_pacing, self.browser_ua = _browser(cfg, self.min_interval)
        # A registry host may also be a browser host (a browser fallback for a source whose regular download
        # fails): the browser profile then applies only to the browser's own requests (relay). Model and
        # owner-key hosts never.
        overlap = self.browser.keys() & (self.model | set(self.owner_key))
        if overlap:
            raise ConfigError(f"{sorted(overlap)[0]} is listed both as a browser host and as a model or owner-key host")
        self.upstream_timeouts = _upstream_timeouts(cfg.get("upstream_timeouts"), self.registry | set(self.browser))
        self.sftp = _sftp_hosts(cfg.get("sftp_hosts"))
        try:
            self.deny_paths = [re.compile(p) for p in (*BUILTIN_DENY_PATHS, *deny)]
        except re.error as exc:
            raise ConfigError(f"bad deny path pattern: {exc}") from exc

    @classmethod
    def from_file(cls, path, approved_sources=frozenset()) -> "Policy":
        try:
            cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigError(f"cannot read egress config: {exc}") from exc
        if not isinstance(cfg, dict):
            raise ConfigError("egress config is not a mapping")
        return cls(cfg, frozenset(approved_sources))

    def profile_for(self, host: str, browser: bool = False) -> str:
        """``browser``: the request comes from the browser relay (lc_browser), which may use the browser
        profile on an approved browser host that is also a registry host."""
        if host in self.model:
            return MODEL
        if host in self.owner_key:
            return OWNER_KEY
        if host in self.browser and (browser or host not in self.registry):
            return BROWSER
        if host in self.registry:
            return REGISTRY
        return CRAWLER

    def pacing_for(self, profile: str) -> dict:
        """The browser's requests within a page (its scripts, the form post) come closer together; the human
        think time between steps is the flow's own (lc_browser)."""
        return self.browser_pacing if profile == BROWSER else self.pacing

    def paced(self, profile: str) -> bool:
        """Registry, owner-key, browser and SFTP hosts go at a person's pace, one request at a time (``pacing``)."""
        return profile in (REGISTRY, OWNER_KEY, BROWSER, SFTP)

    def sftp_entry(self, host: str) -> dict:
        """An SFTP host's source, the credential it logs in with (a name in Secret Manager) and its pinned key."""
        entry = self.sftp[host]
        return {"source": entry["source"], "credential": entry["credential"], "host_key_sha256": entry["host_key_sha256"]}

    def sftp_settings(self, host: str) -> dict:
        """An SFTP host's connect_timeout_s, operation_timeout_s and trace_every_mb (SFTP_SETTINGS: the defaults)."""
        return dict(self.sftp[host]["settings"])

    def _evaluate_sftp(self, method: str, parts) -> Decision:
        host = (parts.hostname or "").lower().rstrip(".")
        entry = self.sftp.get(host)
        if not entry:
            return _deny("sftp-host-not-allowed", "SFTP is allowed only to the configured sftp_hosts (Article 2)")
        if parts.username is not None or parts.password is not None:
            return _deny("url-credentials", "credentials in a URL are not allowed (Article 2.2)")
        try:
            port = parts.port
        except ValueError:
            return _deny("bad-url", "URL cannot be parsed")
        path = re.sub(r"/{2,}", "/", parts.path or "/")
        ctx = dict(profile=SFTP, scheme="sftp", host=host, port=entry["port"], log_path=path)
        if port not in (None, entry["port"]):
            return _deny("bad-port", f"SFTP to {host} only on port {entry['port']}", **ctx)
        if parts.query or parts.fragment:
            return _deny("bad-url", "an SFTP target has no query or fragment", **ctx)
        if method not in ("GET", "HEAD"):
            return _deny("method-not-allowed", f"{method} is not allowed for SFTP: read only (list and get)", **ctx)
        if ".." in path.split("/") or "." in path.split("/"):
            return _deny("bad-path", "'.' and '..' are not allowed in an SFTP path", **ctx)
        if not any(path.startswith(prefix) for prefix in entry["paths"]):
            return _deny("sftp-path-not-allowed", f"only {', '.join(entry['paths'])} may be read on {host}", **ctx)
        if any(p.search(normalise_path(path)) for p in self.deny_paths):
            return _deny("denied-path", "login, account and similar paths are off limits (Article 2.1)", **ctx)
        return Decision(True, "allowed", "within policy", target=path, headers={}, **ctx)

    def rate_limited(self, profile: str) -> bool:
        # Vertex AI is our own paid API with its own quotas, not a third party's site.
        return profile != MODEL

    def evaluate(self, method: str, url: str, headers: dict, browser: bool = False) -> Decision:
        method = method.upper()
        if not url or any(ord(c) <= 0x20 or ord(c) >= 0x7F or c == "\\" for c in url):
            return _deny("bad-url", "URL has spaces, control or non-ASCII characters")
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port
        except ValueError:
            return _deny("bad-url", "URL cannot be parsed")
        if parts.scheme == "sftp":
            return self._evaluate_sftp(method, parts)
        if parts.scheme not in ("http", "https") or not host:
            return _deny("bad-url", "only http and https URLs with a host are allowed")
        if parts.username is not None or parts.password is not None:
            return _deny("url-credentials", "credentials in a URL are not allowed (Article 2.2)")
        host = host.lower().rstrip(".")
        if not host:
            return _deny("bad-url", "URL has no usable host")
        if _is_ip_literal(host):
            return _deny("ip-literal", "targets must be named hosts, not IP addresses (Article 2.3)")
        default_port = 443 if parts.scheme == "https" else 80
        if port not in (None, default_port):
            return _deny("bad-port", "only the standard web ports are allowed (Article 2.3)")

        profile = self.profile_for(host, browser)
        log_path = parts.path or "/"
        ctx = dict(profile=profile, scheme=parts.scheme, host=host, port=default_port, log_path=log_path)

        if profile == OWNER_KEY and self.owner_key[host] not in self.approved:
            return _deny("source-not-approved",
                         f"source {self.owner_key[host]} has no owner-approved credential (Article 2.2)", **ctx)
        if profile != CRAWLER and parts.scheme != "https":
            return _deny("https-required", "official APIs are reached over https only", **ctx)

        allowed = {MODEL: {"POST"}, OWNER_KEY: {"GET", "HEAD", "POST"}, BROWSER: {"GET", "HEAD", "POST"}}.get(profile, self.methods)
        if method not in allowed:
            return _deny("method-not-allowed", f"{method} is not allowed for {profile} traffic", **ctx)

        lowered = {k.lower(): v for k, v in headers.items()}
        if profile in (REGISTRY, BROWSER, CRAWLER):
            sent = sorted(CREDENTIAL_HEADERS & set(lowered))
            if sent:
                return _deny("credentials-not-allowed", f"{sent[0]} header sent to {profile} host (Article 2.2)", **ctx)
            if CREDENTIAL_QUERY.search(unquote(parts.query)):
                return _deny("credentials-not-allowed", f"credential in query to {profile} host (Article 2.2)", **ctx)
        if profile != MODEL:
            norm = normalise_path(parts.path)
            if any(p.search(norm) for p in self.deny_paths):
                return _deny("denied-path", "login, account and similar paths are off limits (Article 2.1)", **ctx)

        keep = FORWARD_HEADERS | (CREDENTIAL_HEADERS - {"proxy-authorization"} if profile in (MODEL, OWNER_KEY) else set())
        if profile == BROWSER:
            keep = keep | BROWSER_HEADERS
        forward = {k: v for k, v in lowered.items() if k in keep}
        forward["user-agent"] = self.user_agent
        if profile == BROWSER:
            # The browser's own User-Agent, so the page works as it would for a person, always naming us.
            agent = " ".join(str(lowered.get("user-agent", "")).split())[:300]
            forward["user-agent"] = f"{agent} {self.browser_ua}".strip() if agent.startswith("Mozilla/") else self.browser_ua
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        return Decision(True, "allowed", "within policy", target=target, headers=forward, **ctx)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    # Numeric forms that resolvers accept as IPv4: 2130706433, 0x7f.1, 127.1
    return bool(re.fullmatch(r"(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+)){0,3}", host))
