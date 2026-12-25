"""Each open issue's evidence for the day: enough for an agent to diagnose it, nothing a record or a secret could leak through.

Owner, 2026-12-25: for every open persistent issue the check-in writes a bundle to the control bucket,
``issues/<key>/<day>.json`` (the register, issues.json, stays the index; docs/issues.md): the issue's fields, the
day's events of its job, and the exception's type, our own message and the traceback's tail as file:line frames.

Scrubbed (``scrub``): only what our code wrote is kept. An event keeps the check-in's own fields (job.KEEP) and
our message; a URL keeps its scheme, host and path (never its query); a quoted value, an email address or a long
run of digits in a message is replaced; a traceback keeps its frames (file, line, function), never the source
lines, locals or a page's text. No credential ever reaches a job's log (lc_core.credentials), so none reaches here.
"""

from __future__ import annotations

import re

FRAME = re.compile(r'File "(?P<path>[^"]+)", line (?P<line>\d+), in (?P<func>[\w<>.]+)')
EXCEPTION = re.compile(r"^(?P<type>[A-Za-z_][\w.]*(?:Error|Exception|Exit|Denied|Halted|Busy|Interrupt))(?::\s?(?P<msg>.*))?$")
URL = re.compile(r"\b(?P<scheme>https?|sftp|gs)://(?P<host>[^/\s\"'<>?#]+)(?P<path>/[^\s\"'<>?#]*)?(?:[?#][^\s\"'<>]*)?")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
DIGITS = re.compile(r"\+?\d[\d \-()]{8,}\d")
MESSAGE_MAX = 300
FRAMES_MAX = 25
EVENTS_MAX = 200


def scrub(text) -> str:
    """Our own message, kept; anything that could be a value taken out."""
    text = " ".join(str(text or "").split())
    urls = []

    def keep_url(m):
        trailing = re.search(r"[.,;:!)\]]+$", m.group(0))  # sentence punctuation after the URL stays in the sentence
        path = (m.group("path") or "").rstrip(".,;:!)]")
        urls.append(f"{m.group('scheme')}://{m.group('host')}{path}")
        return f"\x00{len(urls) - 1}\x00" + (trailing.group(0) if trailing else "")

    text = URL.sub(keep_url, text)
    text = EMAIL.sub("<email>", text)
    text = QUOTED.sub("'<value>'", text)
    text = DIGITS.sub("<digits>", text)
    text = re.sub(r"\x00(\d+)\x00", lambda m: urls[int(m.group(1))], text)
    return text[:MESSAGE_MAX]


def frame(line: str):
    """'File "/usr/local/lib/python3.12/site-packages/lc_core/fetch.py", line 90, in open' -> 'lc_core/fetch.py:90 in open'."""
    m = FRAME.search(line or "")
    if not m:
        return None
    path = m.group("path")
    for marker in ("site-packages/", "/app/"):
        if marker in path:
            path = path.split(marker, 1)[1]
    if path.startswith("/"):
        path = path.rsplit("/", 1)[-1]  # an interpreter's own file: its name only
    return f"{path}:{m.group('line')} in {m.group('func')}"


def bundle(issue: dict, entries: list, keep: tuple, day: str) -> dict:
    """The evidence: the issue's fields, its job's events of the day (``entries``: Cloud Logging entries, oldest
    first), and the last exception's type, our message and frames."""
    events, frames, exceptions = [], [], []
    for e in entries:
        payload = e.get("jsonPayload")
        labels = e.get("labels") or {}
        run = labels.get("run.googleapis.com/execution_name")
        if isinstance(payload, dict) and payload.get("event"):
            kept = {k: payload[k] for k in keep if k in payload and not isinstance(payload[k], (dict, list))}
            if payload.get("message"):
                kept["message"] = scrub(payload["message"])
            if isinstance(kept.get("reason"), str):
                kept["reason"] = scrub(kept["reason"])
            events.append({"ts": (e.get("timestamp") or "")[:19], **({"run": run} if run else {}), **kept})
            continue
        text = e.get("textPayload") or ""
        for line in text.splitlines() or [text]:
            line = line.strip()
            f = frame(line)
            if f:
                frames.append(f)
                continue
            m = EXCEPTION.match(line)
            if m:
                exceptions.append({"type": m.group("type").rsplit(".", 1)[-1], "message": scrub(m.group("msg") or ""),
                                   **({"run": run} if run else {}), "ts": (e.get("timestamp") or "")[:19]})
                frames.append(f"-- {m.group('type').rsplit('.', 1)[-1]}")
    fields = ("key", "scope", "component", "subject", "label", "class", "state", "action", "firstSeen", "lastSeen",
              "daysSeen", "held", "job", "detail")
    return {"version": 1, "day": day, "issue": {k: issue.get(k) for k in fields if issue.get(k) is not None},
            "events": events[-EVENTS_MAX:], "exception": exceptions[-1] if exceptions else None,
            "exceptions": len(exceptions), "frames": frames[-FRAMES_MAX:]}
