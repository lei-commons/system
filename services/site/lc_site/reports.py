"""The admin area's Reports tab (owner, 2026-12-27: "Make anomaly report available under admin/reports tab rather
than an external claude report. Once admin marks that as read (no need for 2-fa for that action), it can be
removed after "n" days (default to 7).").

GET  /api/v1/admin/reports              every report, newest first, read or unread, with its headline figures.
                                         Removes the reports read more than ``remove_after_read_days`` ago first
                                         (at most once every SWEEP_SECONDS).
GET  /api/v1/admin/reports/<kind>/<id>  one report in full.
POST /api/v1/admin/reports/read         {"kind", "id"}, same-origin JSON: the owner marks the report read. The one
                                         admin step that takes no authenticator code (owner's decision): it only
                                         starts the report's removal clock. IAP's re-authentication still guards it,
                                         and it is recorded in the decision log like every admin action.

A report kind is kept in a private bucket of its own, one report per day under ``<day>/`` (KINDS below; the bucket
is ``<project>-<suffix>``, as the site names every bucket). ``<day>/read.json`` ({"readAt", "by", "version"})
marks it read: kept beside the report, in the cloud, never in the browser. A report written again (a rerun the
same day: a new ``version``) is unread again. A report read more than ``remove_after_read_days`` ago is removed:
every object under its day is deleted, and the removal recorded in the decision log. Unread reports are never
removed here; the bucket's own lifecycle still deletes every report after its retention.

The only kind for now is the anomaly impact replay (lc_ingest.impact, docs/anomaly-impact.md). Its examples are
shown as the job wrote them, which never keeps a contact-like value or an address; the page shows only the fields
named here, and the offending value only for the kinds whose value may be shown (lc_core.trial_checks).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from lc_core.decisions import public_actor
from lc_core.owner import Outcome
from lc_core.trial_checks import EXAMPLE_CHARS, EXAMPLE_KINDS

DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
READ = "read.json"
MAX_BODY = 1024
CACHE_SECONDS = 60
SWEEP_SECONDS = 3600  # expired read reports are removed at most once an hour, when the list is asked for
TOP_SOURCES = 3  # per kind in a report's kinds table
DEFAULT_REMOVE_AFTER_READ_DAYS = 7


# ---- settings: config/site.yaml reports ----

def settings(config: dict) -> dict:
    """{"remove_after_read_days"}: config/site.yaml ``reports``, 7 days unless it says otherwise (1 to 365)."""
    section = (config or {}).get("reports") or {}
    days = section.get("remove_after_read_days", DEFAULT_REMOVE_AFTER_READ_DAYS)
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 365:
        raise ValueError("config/site.yaml reports.remove_after_read_days must be a whole number of days, 1 to 365")
    return {"remove_after_read_days": days}


def default_path() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:  # the repository in development; the image sets LC_SITE_CONFIG
        candidate = parent / "config" / "site.yaml"
        if candidate.exists():
            return candidate
    return here.parent / "site.yaml"


def load(path=None) -> dict:
    path = Path(path or os.environ.get("LC_SITE_CONFIG") or default_path())
    return settings(yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {})


# ---- report kinds ----

def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _counts(value) -> dict:
    """{name: number} only; anything else in the file is left out."""
    return {str(k): v for k, v in (value or {}).items() if _number(v) is not None} if isinstance(value, dict) else {}


class DayReports:
    """A kind of report kept in its own bucket, one report per day under ``<day>/``, ``main`` its main file."""

    kind, title, bucket_suffix, main = "", "", "", ""

    def __init__(self, bucket):
        self.bucket = bucket

    def json(self, name: str):
        blob = self.bucket.blob(name)
        return json.loads(blob.download_as_bytes()) if blob.exists() else None

    def days(self) -> dict:
        """{day: {"main": bool, "read": bool}}: the days with any object, from one listing."""
        out = {}
        for blob in self.bucket.list_blobs():
            day, _, rest = blob.name.partition("/")
            if DAY.match(day):
                into = out.setdefault(day, {"main": False, "read": False})
                into["main"] |= rest == self.main
                into["read"] |= rest == READ
        return out

    def write_read(self, day: str, marker: dict) -> None:
        self.bucket.blob(f"{day}/{READ}").upload_from_string(json.dumps(marker, sort_keys=True),
                                                             content_type="application/json")

    def remove(self, day: str) -> int:
        """Delete every object of the day's report; how many."""
        if not DAY.match(day):
            raise ValueError(f"not a day: {day!r}")
        blobs = list(self.bucket.list_blobs(prefix=f"{day}/"))
        for blob in blobs:
            blob.delete()
        return len(blobs)

    # Each kind says what its report is: its version (a rerun is a new report), its headline and its full view.
    def version(self, main: dict) -> str:
        raise NotImplementedError

    def headline(self, main: dict) -> dict:
        raise NotImplementedError

    def detail(self, day: str, main: dict) -> dict:
        raise NotImplementedError


class AnomalyImpact(DayReports):
    """The anomaly impact replay (lc_ingest.impact): ``<day>/summary.json`` and ``<day>/sources/<source>.json``."""

    kind, title, bucket_suffix, main = "anomaly-impact", "Anomaly impact replay", "anomaly-impact", "summary.json"
    description = ("What enforcing the anomaly rules would do to the records already in production, source by source "
                   "(docs/anomaly-impact.md). Nothing was changed.")

    def version(self, main: dict) -> str:
        return str(main.get("execution") or "")

    def headline(self, main: dict) -> dict:
        t = main.get("total") or {}
        return {"sources": _number(t.get("sources")), "records": _number(t.get("records")),
                "anomalousRecords": _number(t.get("anomalousRecords")), "anomalousPct": _number(t.get("anomalousPct")),
                "publishedWithFieldsChanged": _number(t.get("publishedWithFieldsChanged")),
                "wouldHold": len(t.get("wouldHold") or [])}

    @staticmethod
    def _example(e: dict) -> dict:
        out = {k: str(e[k]) for k in ("directoryId", "registrationNumber", "kind", "field", "action", "reason", "rule")
               if e.get(k) is not None}
        # The value only where the job may keep one (dates and name shapes), as it wrote it.
        if e.get("value") is not None and e.get("kind") in EXAMPLE_KINDS:
            out["value"] = str(e["value"])[:EXAMPLE_CHARS]
        return out

    def _kinds(self, kinds) -> list:
        out = []
        for kind, k in (kinds or {}).items():
            actions = _counts(k.get("actions"))
            out.append({"kind": str(kind), "reason": str(k.get("reason") or ""), "actions": actions,
                        "count": sum(actions.values()),
                        "examples": [self._example(e) for e in (k.get("examples") or []) if isinstance(e, dict)]})
        return sorted(out, key=lambda k: (-k["count"], k["kind"]))

    def detail(self, day: str, main: dict) -> dict:
        t = main.get("total") or {}
        sources, top = [], {}
        for source, s in sorted((main.get("sources") or {}).items()):
            # The source's own report keeps up to 10 examples per kind; the summary keeps 3. Use it when it's there.
            full = self.json(f"{day}/sources/{source}.json")
            if not (isinstance(full, dict) and full.get("execution") == main.get("execution")):
                full = None
            kinds = self._kinds((full or s).get("kinds"))
            label = str(s.get("label") or source)
            for k in kinds:
                top.setdefault(k["kind"], []).append({"source": str(source), "label": label, "count": k["count"]})
            sources.append({"source": str(source), "label": label, "stored": bool(s.get("stored", True)),
                            **{key: _number(s.get(key)) for key in ("records", "tombstones", "anomalousRecords",
                                                                    "anomalousPct", "publishedWithFieldsChanged")},
                            "wouldHold": bool(s.get("wouldHold")), "withheldFields": _counts(s.get("withheldFields")),
                            "passed": _counts(s.get("passed")),
                            "fields": {str(f): _counts(a) for f, a in (s.get("fields") or {}).items()},
                            "kinds": kinds, "examplesFrom": "source report" if full else "summary"})
        kinds = []
        for kind, k in (t.get("kinds") or {}).items():
            actions = _counts(k.get("actions"))
            ranked = sorted(top.get(kind, []), key=lambda x: (-x["count"], x["source"]))
            kinds.append({"kind": str(kind), "reason": str(k.get("reason") or ""), "actions": actions,
                          "count": sum(actions.values()), "sources": _number(k.get("sources")),
                          "topSources": ranked[:TOP_SOURCES]})
        kinds.sort(key=lambda k: (-k["count"], k["kind"]))
        sources.sort(key=lambda s: (-(s["anomalousRecords"] or 0), -(s["publishedWithFieldsChanged"] or 0), s["source"]))
        return {"at": str(main.get("at") or day), "modeNow": str(main.get("modeNow") or ""),
                "rules": str(main.get("rules") or ""), "maxAnomalousPct": _number(main.get("maxAnomalousPct")),
                "total": {**{key: _number(t.get(key)) for key in ("sources", "records", "tombstones", "anomalousRecords",
                                                                  "anomalousPct", "publishedWithFieldsChanged")},
                          "wouldHold": [str(s) for s in (t.get("wouldHold") or [])]},
                "kinds": kinds, "withheldFields": _counts(t.get("withheldFields")), "passed": _counts(t.get("passed")),
                "fields": {str(f): _counts(a) for f, a in (t.get("fields") or {}).items()},
                "sources": sources,
                "skipped": [{"source": str(s.get("source") or ""), "why": str(s.get("why") or "")}
                            for s in (main.get("skipped") or []) if isinstance(s, dict)]}


# Every kind of report the tab shows, by name. A new kind: a DayReports subclass here, its bucket (Terraform, with
# the site's access to it), and a view for its detail in static/views/reports.js.
KINDS = {k.kind: k for k in (AnomalyImpact,)}


def buckets_for(project: str, client) -> list:
    """Each kind over its bucket, ``<project>-<suffix>`` as the site names every bucket."""
    return [k(client.bucket(f"{project}-{k.bucket_suffix}")) for k in KINDS.values()]


# ---- the tab ----

def _parse(ts: str):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


class Reports:
    """``kinds``: DayReports over their buckets; ``record`` keeps a decision-log event."""

    def __init__(self, kinds, *, record, remove_after_read_days: int = DEFAULT_REMOVE_AFTER_READ_DAYS, clock=None,
                 monotonic=time.monotonic, log=None):
        self.kinds = {k.kind: k for k in kinds}
        self._record, self.remove_after = record, timedelta(days=remove_after_read_days)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic
        self.log = log or (lambda r: print(json.dumps(r, sort_keys=True), flush=True))
        self._cache, self._cached_at, self._swept_at = None, None, None
        self._lock = threading.Lock()

    def _now(self) -> str:
        return self.clock().strftime("%Y-%m-%dT%H:%M:%SZ")

    def _event(self, event: dict) -> dict:
        try:
            self._record(event)
        except Exception as exc:  # the step stands; failing to log it is itself logged
            self.log({"event": "decision-unrecorded", "action": event["action"], "error": type(exc).__name__})
        return event

    def _state(self, report: DayReports, day: str, main: dict, read: bool) -> dict:
        """{"read": the marker if it is for this version of the report, else None, "removeOn": its removal day}."""
        marker = report.json(f"{day}/{READ}") if read else None
        if not (isinstance(marker, dict) and marker.get("version") == report.version(main)
                and _parse(marker.get("readAt"))):
            return {"read": None, "removeOn": None}
        when = _parse(marker["readAt"]) + self.remove_after
        return {"read": {"readAt": marker["readAt"], "by": public_actor(marker.get("by"))},
                "removeOn": when.strftime("%Y-%m-%dT%H:%M:%SZ")}

    # ---- reading ----
    def listing(self) -> dict:
        self.sweep()
        with self._lock:
            if self._cache is not None and self._monotonic() - self._cached_at < CACHE_SECONDS:
                return self._cache
        out, errors = [], []
        for report in self.kinds.values():
            try:
                days = report.days()
                for day, has in days.items():
                    if not has["main"]:
                        continue  # still being written, or removed
                    main = report.json(f"{day}/{report.main}")
                    if not isinstance(main, dict):
                        continue
                    out.append({"kind": report.kind, "kindTitle": report.title, "id": day, "at": day,
                                "headline": report.headline(main), **self._state(report, day, main, has["read"])})
            except Exception as exc:  # one kind unreadable: the others still show
                errors.append({"kind": report.kind, "error": type(exc).__name__})
        out.sort(key=lambda r: (r["id"], r["kind"]), reverse=True)
        result = {"reports": out, "unread": sum(1 for r in out if r["read"] is None),
                  "removeAfterReadDays": self.remove_after.days, "errors": errors,
                  "kinds": [{"kind": k.kind, "title": k.title, "description": getattr(k, "description", "")}
                            for k in self.kinds.values()]}
        with self._lock:
            self._cache, self._cached_at = result, self._monotonic()
        return result

    def report(self, kind: str, day: str):
        report = self.kinds.get(kind)
        if report is None or not DAY.match(day or ""):
            return None
        main = report.json(f"{day}/{report.main}")
        if not isinstance(main, dict):
            return None
        read = report.bucket.blob(f"{day}/{READ}").exists()
        return {"kind": kind, "kindTitle": report.title, "id": day, "description": getattr(report, "description", ""),
                "removeAfterReadDays": self.remove_after.days, **self._state(report, day, main, read),
                **report.detail(day, main)}

    # ---- removing ----
    def sweep(self, force: bool = False) -> list:
        """Remove every report read more than ``remove_after_read_days`` ago (at most once every SWEEP_SECONDS)."""
        with self._lock:
            if not force and self._swept_at is not None and self._monotonic() - self._swept_at < SWEEP_SECONDS:
                return []
            self._swept_at = self._monotonic()
        now, removed = self.clock(), []
        for report in self.kinds.values():
            try:
                days = report.days()
            except Exception as exc:
                self.log({"event": "reports-unlisted", "kind": report.kind, "error": type(exc).__name__})
                continue
            for day, has in sorted(days.items()):
                if not has["read"]:
                    continue  # never read: only the bucket's lifecycle removes it
                try:
                    main = report.json(f"{day}/{report.main}")
                    state = self._state(report, day, main if isinstance(main, dict) else {}, True)
                    if state["read"] is None or _parse(state["removeOn"]) >= now:  # read more than n days ago
                        continue
                    count = report.remove(day)
                except Exception as exc:
                    self.log({"event": "report-not-removed", "kind": report.kind, "id": day,
                              "error": type(exc).__name__})
                    continue
                removed.append({"kind": report.kind, "id": day, "objects": count})
                self._event({"ts": self._now(), "actor": "service:site", "action": f"report-removed:{report.kind}/{day}",
                             "subject": f"report {report.kind} {day}", "trigger": "site", "decision": "done",
                             "reason": f"read on {state['read']['readAt'][:10]}, more than "
                                       f"{self.remove_after.days} days ago; {count} objects deleted",
                             "component": "reports"})
        if removed:
            with self._lock:
                self._cache = None
        return removed

    # ---- marking read ----
    def handle(self, email: str, headers, body: bytes) -> Outcome:
        if headers.get("Sec-Fetch-Site") != "same-origin":
            return Outcome(403, "Changes must come from this site's own pages.")
        if not (headers.get("Content-Type") or "").startswith("application/json"):
            return Outcome(415, "Send it as JSON.")
        if not body or len(body) > MAX_BODY:
            return Outcome(400, "The request is empty or too big.")
        try:
            data = json.loads(body)
            kind, day = str(data["kind"]), str(data["id"])
        except (ValueError, KeyError, TypeError):
            return Outcome(400, "Send the report's kind and id.")
        report = self.kinds.get(kind)
        if report is None or not DAY.match(day):
            return Outcome(404, "There's no such report.")
        try:
            main = report.json(f"{day}/{report.main}")
        except Exception as exc:
            return Outcome(503, f"The report can't be read right now ({type(exc).__name__}), so nothing changed.")
        if not isinstance(main, dict):
            return Outcome(404, "There's no such report (it may have been removed).")
        state = self._state(report, day, main, report.bucket.blob(f"{day}/{READ}").exists())
        if state["read"] is not None:
            return Outcome(200, f"Already marked read; it will be removed on {state['removeOn'][:10]}.")
        now = self._now()
        subject = f"report {kind} {day}"
        try:
            report.write_read(day, {"readAt": now, "by": public_actor(f"owner:{email}"), "version": report.version(main)})
        except Exception as exc:
            self._event({"ts": now, "actor": f"owner:{email}", "action": f"report-read:{kind}/{day}", "subject": subject,
                         "trigger": "site", "decision": "failed", "component": "reports",
                         "reason": f"the read mark couldn't be stored ({type(exc).__name__})"})
            return Outcome(502, f"It didn't work: the read mark couldn't be stored ({type(exc).__name__}).")
        event = self._event({"ts": now, "actor": f"owner:{email}", "action": f"report-read:{kind}/{day}",
                             "subject": subject, "trigger": "site", "decision": "done", "component": "reports",
                             "reason": f"marked read; removed after {self.remove_after.days} days"})
        with self._lock:
            self._cache = None
        remove_on = (_parse(now) + self.remove_after).strftime("%Y-%m-%d")
        return Outcome(200, f"Marked read. It will be removed on {remove_on}.", event)
