"""The decision log in Cloud Storage: what each job run decided, sealed into one chain per day.

The log bucket is create-only for every writer: versioned, with a retention
period, so nothing can be appended to, edited or deleted. So the log is built in
two steps:

1. Each job run collects its decisions from its own structured log records (see
   ``Recorder``) and writes them as one new object, ``runs/<day>/<time>-<actor>-<run>.jsonl``.
   The events in the object are chained among themselves.
2. Each day, the snapshot job seals the previous day (``seal_day``). It reads that day's
   run objects, orders every event by time, and chains them all from the last
   sealed day's head. It writes ``chains/<day>.jsonl`` once, and its head goes into
   the snapshot manifest, which the release workflow anchors in Sigstore Rekor.
   Anyone can then check a day with ``lc_core.events.verify``, starting from the previous day's head.

Events hold counts, keys and reasons, never record contents: the log becomes
public with the rest of the system.
"""

from __future__ import annotations

import json
import os
from datetime import date as Date, timedelta
from typing import Callable

from .events import DECISIONS, GENESIS, DecisionLog, Event, utcnow, verify

SCALARS = (int, float, str, bool)


def _n(value) -> str:
    """A count with thousands separators: 167,618."""
    return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else str(value)


def _took(seconds) -> str:
    """A run's length in words: 45 s, 12 min, 1 h 33 min."""
    seconds = round(seconds or 0)
    if seconds < 60:
        return f"{seconds} s"
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


def _refs(record: dict, skip=("event", "reason")) -> dict:
    """Scalar fields only: counts, keys, hashes. Nested values are left out."""
    return {k: v for k, v in sorted(record.items()) if k not in skip and isinstance(v, SCALARS) and v is not None}


def _event(actor: str, record: dict) -> Event | None:
    """The decision a structured log record stands for, or None if it isn't one."""
    kind = record.get("event")
    subject = " ".join(str(record[k]) for k in ("source", "publish") if record.get(k)) or actor.split(":", 1)[-1]
    if kind == "done":
        reason = (f"{_n(record.get('changes', 0))} changes ({_n(record.get('new_records', 0))} new, "
                  f"{_n(record.get('existing_changed', 0))} changed); {_n(record.get('total', 0))} records stored")
        return Event(actor, "ingested", subject, "done", reason, refs=_refs(record))
    if kind == "held":
        return Event(actor, "ingested", subject, "held", record.get("reason") or "the volume guard held the update",
                     refs=_refs(record))
    if kind == "mapping-upgrade":
        why = " ".join(str(record.get("reason") or "").split())[:300]
        reason = (f"{_n(record.get('changed', 0))} of {_n(record.get('total', 0))} records changed, past the volume guard's "
                  f"{record.get('max_fraction', '?')}; a one-time mapping upgrade approved by the "
                  f"{record.get('approved_by', '?')} on {record.get('approved_on', '?')}" + (f": {why}" if why else ""))
        return Event(actor, "let a mapping upgrade through for", subject, "approved", reason, refs=_refs(record))
    if kind == "gleif-rekeyed":  # lc_ingest.rekey: the identity rules reached every stored GLEIF record
        by = record.get("movedByAuthority") or {}
        per = ", ".join(f"{k} {_n(v)}" for k, v in sorted(by.items())) or "none"
        reason = (f"{_n(record.get('moved', 0))} records moved to their register's ID ({per}); "
                  f"{_n(record.get('tombstones', 0))} old IDs kept as merged tombstones; "
                  f"{_n(record.get('keptApart', 0))} kept apart as possible duplicates; "
                  f"{_n(record.get('total', 0))} records stored")
        refs = {**_refs(record), **{f"moved_{k}": v for k, v in by.items() if isinstance(v, int)}}
        return Event(actor, "re-keyed", f"{subject} rules {record.get('rules', '?')}", "done", reason, refs=refs)
    if kind == "already-done":
        return Event(actor, "checked", subject, "skipped", "already ingested", refs=_refs(record))
    if kind == "built":
        reason = f"{_n(record.get('records', 0))} records, {_n(record.get('relationships', 0))} relationships"
        return Event(actor, "built", f"snapshot {record.get('date', '')}".strip(), "done", reason, refs=_refs(record))
    if kind == "v3-built":  # lc_publish.shadow: made beside v2, read by nothing
        reason = (f"{_n(record.get('datasets', 0))} datasets, {_n(record.get('records', 0))} records, the same as v2's; "
                  "in shadow, nothing reads it")
        return Event(actor, "built", f"snapshot v3 {record.get('date', '')}".strip(), "done", reason, refs=_refs(record))
    if kind in ("v3-dropped", "v3-waiting"):
        why = " ".join(str(record.get("reason") or "").split())[:300]
        return Event(actor, "built", f"snapshot v3 {record.get('date', '')}".strip(),
                     "failed" if kind == "v3-dropped" else "skipped", why or kind, refs=_refs(record))
    if kind == "loaded":
        reason = f"{_n(record.get('records', 0))} records loaded in {record.get('seconds', 0)} s"
        return Event(actor, "loaded", f"snapshot {record.get('date', '')}".strip(), "done", reason, refs=_refs(record))
    if kind == "already-loaded":
        return Event(actor, "checked", f"snapshot {record.get('date', '')}".strip(), "skipped", "already loaded",
                     refs=_refs(record))
    if kind in ("halted", "busy", "no-snapshot"):
        reasons = {"halted": "the system isn't running", "busy": "another run is doing this work",
                   "no-snapshot": "there is no snapshot yet"}
        detail = record.get("reason")
        return Event(actor, "checked", subject, "skipped", f"{reasons[kind]}: {detail}" if detail else reasons[kind],
                     refs=_refs(record))
    if kind == "sources-included":
        excluded = record.get("excluded")
        reason = f"included {record.get('included') or 'no sources'}" + (f"; excluded (not approved): {excluded}" if excluded else "")
        return Event(actor, "selected", "snapshot sources", "done", reason, refs=_refs(record))
    if kind == "reconciled":
        reason = (f"{_n(record.get('absent', 0))} of {_n(record.get('total', 0))} records were in no part of the month's file "
                  "and are labelled absent from the source")
        return Event(actor, "reconciled", subject, "done", reason, refs=_refs(record))
    if kind.startswith("parts-"):  # load_db.parts: each source's own values, beside the directory; never the load itself
        decision = {"parts-filled": "done", "parts-kept": "done", "parts-waiting": "skipped"}.get(kind, "failed")
        why = " ".join(str(record.get("reason") or "").split())[:300]
        reason = why or f"{_n(record.get('linked', 0))} records from several sources, the same as the directory's"
        return Event(actor, "kept each source's part for", f"snapshot {record.get('date', '')}".strip(), decision, reason,
                     refs=_refs(record))
    if kind == "reconcile-skipped":
        return Event(actor, "reconciled", subject, "skipped", record.get("reason") or "skipped", refs=_refs(record))
    if kind == "exported":
        reason = (f"{_n(record.get('changes', 0))} new change files, {_n(record.get('baseline', 0))} baseline shards; "
                  f"{_n(record.get('total_changes', 0))} change files in the ledger")
        return Event(actor, "exported", f"ledger {subject}", "done", reason, refs=_refs(record))
    if kind == "rebuilt":
        ok = not record.get("mismatchedShards")
        reason = (f"all {_n(record.get('shards', 0))} shards rebuild from the ledger ({_n(record.get('records', 0))} records)" if ok
                  else f"{_n(record['mismatchedShards'])} shards don't rebuild from the ledger")
        return Event(actor, "verified", f"ledger {subject}", "done" if ok else "failed", reason, refs=_refs(record))
    if kind == "rebuild-skipped":
        return Event(actor, "verified", f"ledger {subject}", "skipped", record.get("reason") or "skipped", refs=_refs(record))
    if kind == "log-sealed":
        if not record.get("days"):
            return None
        reason = f"{_n(record['days'])} day(s) sealed; {record.get('day')} has {record.get('events', 0)} events"
        return Event(actor, "sealed", "decision log", "done", reason, refs=_refs(record))
    if kind == "log-unsealed":
        return Event(actor, "sealed", "decision log", "failed", f"stopped with {record.get('error', 'an error')}",
                     refs=_refs(record))
    if kind == "impact-done":  # lc_ingest.impact: what enforcing the anomaly rules would do; nothing was changed
        held = record.get("wouldHold") or []
        reason = (f"{_n(record.get('records', 0))} records of {_n(record.get('sources', 0))} production sources replayed: "
                  f"{_n(record.get('anomalousRecords', 0))} would be anomalous ({record.get('anomalousPct', 0)}%), "
                  f"{_n(record.get('publishedWithFieldsChanged', 0))} published with a field repaired or withheld; "
                  f"{len(held)} source(s) would be held" + (f" ({', '.join(map(str, held))})" if held else "")
                  + "; no store was changed")
        return Event(actor, "measured", f"anomaly impact {record.get('at', '')}".strip(), "done", reason[:1000],
                     refs=_refs(record))
    if kind == "failed":
        message = " ".join(str(record.get("message") or "").split())[:300]
        if record.get("refused"):
            reason = f"the source refused us (HTTP {record.get('status')}), not a fault on our side" + (f": {message}" if message else "")
            return Event(actor, "refused", subject, "failed", reason, refs=_refs(record))
        reason = f"stopped with {record.get('error', 'an error')}" + (f": {message}" if message else "")
        return Event(actor, "ran", subject, "failed", reason, refs=_refs(record))
    if kind == "fallback-skipped":
        return Event(actor, "considered a browser fallback for", subject, "skipped", record.get("reason") or "not needed",
                     refs=_refs(record))
    if kind == "fallback-started":
        return Event(actor, "fell back to a browser for", subject, "done",
                     f"the regular download keeps failing: {record.get('reason') or ''}".strip(), refs=_refs(record))
    if kind == "fallback-used":
        ok = record.get("outcome") in ("done", "already-done")
        return Event(actor, "fetched with a browser", subject, "done" if ok else "failed",
                     f"browser fallback ended {record.get('outcome')}", refs=_refs(record))
    if kind in ("bad-download", "download-recovered", "download-failed"):
        why = " ".join(str(record.get("reason") or "").split())[:300]
        if kind == "bad-download":
            reason = f"attempt {record.get('attempt', '?')} was bad, fetching again" + (f": {why}" if why else "")
        elif kind == "download-recovered":
            reason = f"good on attempt {record.get('attempt', '?')}"
        else:
            reason = f"still bad after {record.get('attempts', '?')} attempts" + (f": {why}" if why else "")
        return Event(actor, "downloaded", subject, "done" if kind == "download-recovered" else "failed", reason,
                     refs=_refs(record))
    if kind == "denied":
        return Event(actor, "fetched", subject, "failed", record.get("reason") or "the gateway refused the request",
                     refs=_refs(record))
    if kind in ("issue-opened", "issue-closed", "issue-escalated"):  # the issue register (lc_core.issues)
        action = {"issue-opened": "opened", "issue-closed": "closed", "issue-escalated": "escalated"}[kind]
        why = record.get("why") or (f"held {record.get('days')} days" if kind == "issue-escalated" else "")
        reason = (f"{record.get('class')}: " if record.get("class") and kind == "issue-opened" else "") + str(why)
        if kind == "issue-closed":
            reason = f"{why} after {record.get('days', '?')} day(s)"
        return Event(actor, action, f"issue {record.get('key', '')}", "done", reason.strip(), refs=_refs(record))
    if kind in ("source-held", "hold-lifted"):  # an automatic hold on a source that is down (lc_core.issues)
        action = "held" if kind == "source-held" else "lifted the hold on"
        return Event(actor, action, str(record.get("source", "")), "done", str(record.get("why") or ""), refs=_refs(record))
    if kind == "source-unavailable":
        reason = str(record.get("why") or "the source is unavailable")
        return Event(actor, "left alone", subject, "skipped", reason, refs=_refs(record))
    if kind == "trial-started":  # a source on trial (docs/source-trials.md): every run's start and end (owner, 2026-12-28)
        return Event(actor, "started the trial of", subject, "done", "measuring only; nothing is published", refs=_refs(record))
    if kind == "trial-finished":
        outcome = str(record.get("outcome") or "failed")
        took = _took(record.get("seconds"))
        why = " ".join(str(record.get("why") or "").split())[:300]
        if outcome == "done":
            decision, reason = "done", f"{_n(record.get('records', 0))} records measured in {took}"
        elif outcome == "already-done":
            decision, reason = "skipped", f"nothing new to measure; took {took}"
        elif outcome in ("failed", "denied"):
            decision, reason = "failed", f"failed after {took}" + (f": {why}" if why else "")
        else:  # waiting for a credential or a file, still down, busy, or the system isn't running
            decision, reason = "skipped", f"{outcome} after {took}" + (f": {why}" if why else "")
        return Event(actor, "finished the trial of", subject, decision, reason, refs=_refs(record))
    if kind == "recovery-started":  # services/checkin: one run of the cycle when the day's didn't finish
        what = "a recovery run" if record.get("recovery") else "a catch-up run"
        return Event(actor, "started", f"{what} of the daily cycle", "done", record.get("reason") or "", refs=_refs(record))
    return None


# A source's own answers that mean "not you" (owner decision 2026-11-18): such a failure is an outside
# refusal, not a fault in our system, so a cycle whose only failures are refusals still counts as clean.
REFUSAL_STATUSES = (401, 403, 429, 451)


def refusal_status(exc: BaseException):
    """The HTTP status if ``exc`` (or anything that caused it) is the source refusing us, else None."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        status = getattr(exc, "status", None)
        if type(exc).__name__ in ("FetchError", "IncompleteDownload") and status in REFUSAL_STATUSES:
            return status
        exc = exc.__cause__ or exc.__context__
    return None


def answer_status(exc: BaseException):
    """The HTTP status the source answered with, if ``exc`` (or anything that caused it) carries one."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        status = getattr(exc, "status", None)
        if type(exc).__name__ in ("FetchError", "IncompleteDownload") and isinstance(status, int):
            return status
        exc = exc.__cause__ or exc.__context__
    return None


def failure(exc: BaseException) -> dict:
    """The record a job logs when it stops with ``exc``: its type, the first line of its message, and whether
    the source refused us (an outside refusal) rather than something failing on our side."""
    lines = str(exc).strip().splitlines()
    record = {"event": "failed", "error": type(exc).__name__, "message": lines[0][:300] if lines else ""}
    status = refusal_status(exc)
    if status is not None:
        record.update(refused=True, status=status)
    else:  # the source's own answer (a 503 while it is down), for the issue register's class (lc_core.issues)
        status = answer_status(exc)
        if status is not None:
            record["status"] = status
    if getattr(exc, "rule", None):  # the gateway's conduct rule (lc_core.fetch.Denied)
        record["rule"] = exc.rule
    return record


class Recorder:
    """Wraps a job's ``log``: passes every record on, and keeps the ones that are decisions.

    >>> r = Recorder("job:test", log=lambda record: None)
    >>> r({"event": "already-done", "source": "gleif", "publish": "2026-11-08T08:00 full"})
    >>> r({"event": "progress", "shard": 3})
    >>> [(e.action, e.subject, e.decision) for e in r.events]
    [('checked', 'gleif 2026-11-08T08:00 full', 'skipped')]
    """

    def __init__(self, actor: str, log: Callable[[dict], None], run_id: str = "", trigger: str = ""):
        self.actor, self._log, self.events = actor, log, []
        self.run_id = run_id or os.environ.get("CLOUD_RUN_EXECUTION", "")
        self.trigger = trigger or ("cloud-run-job" if self.run_id else "")

    def __call__(self, record: dict) -> None:
        self._log(record)
        event = _event(self.actor, record)
        if event is not None:
            event.trigger, event.run_id = self.trigger, self.run_id
            self.events.append(event)

    def now(self, record: dict, bucket, label: str) -> str | None:
        """Log one record and write its event at once, as an object of its own, not with the run's others at its end:
        a run still going, or killed before it could write, then shows in the log. Never raises."""
        self._log(record)
        try:
            event = _event(self.actor, record)
            if event is None:
                return None
            event.trigger, event.run_id = self.trigger, self.run_id
            entry = {k: getattr(event, k) for k in CORE}
            return write_events(bucket, [entry], label=f"{label}-{self.run_id or 'local'}")
        except Exception as exc:  # recorded in the job's own log instead
            self._log({"event": "decisions-unwritten", "error": type(exc).__name__})
            return None

    def write(self, bucket, workdir: str = "/tmp") -> str | None:
        """Write this run's events as one new object. Never raises: the log must not stop the work."""
        if not self.events:
            return None
        try:
            path = os.path.join(workdir, f"decisions-{os.getpid()}.jsonl")
            if os.path.exists(path):
                os.remove(path)
            chain = DecisionLog(path)
            for event in self.events:
                chain.append(event)
            first = self.events[0].ts
            safe_actor = self.actor.replace(":", "-").replace("/", "-")
            name = f"runs/{first[:10]}/{first.replace(':', '')}-{safe_actor}-{self.run_id or 'local'}.jsonl"
            bucket.blob(name).upload_from_filename(path, if_generation_match=0, content_type="application/x-ndjson")
            os.remove(path)
            self._log({"event": "decisions-written", "object": name, "count": len(self.events)})
            return name
        except Exception as exc:  # recorded in the job's own log instead
            self._log({"event": "decisions-unwritten", "error": type(exc).__name__})
            return None


def _previous_head(bucket, day: str) -> tuple[str, str]:
    """(head, day) of the latest sealed day before ``day``, or (GENESIS, "") if none."""
    sealed = sorted(b.name for b in bucket.list_blobs(prefix="chains/") if b.name.endswith(".json") and b.name < f"chains/{day}")
    if not sealed:
        return GENESIS, ""
    meta = json.loads(bucket.blob(sealed[-1]).download_as_bytes())
    return meta["head"], meta["day"]


def seal_day(bucket, day: str, workdir: str = "/tmp") -> dict:
    """Chain every event of ``day`` (YYYY-MM-DD) after the last sealed day, once.

    Returns the seal: {day, head, events, previousDay, previousHead}. If the day
    is already sealed, returns the existing seal unchanged.
    """
    meta_blob = bucket.blob(f"chains/{day}.json")
    if meta_blob.exists():
        return json.loads(meta_blob.download_as_bytes())
    previous, previous_day = _previous_head(bucket, day)
    events = []
    for blob in sorted(bucket.list_blobs(prefix=f"runs/{day}/"), key=lambda b: b.name):
        for line in blob.download_as_text().splitlines():
            if line.strip():
                d = json.loads(line)
                events.append((d["ts"], blob.name, d))
    events.sort(key=lambda e: (e[0], e[1]))
    path = os.path.join(workdir, f"chain-{day}.jsonl")
    if os.path.exists(path):
        os.remove(path)
    chain = DecisionLog(path)
    chain._head = previous  # the chain carries on from the last sealed day
    for ts, source, d in events:
        refs = dict(d.get("refs") or {}, runObject=source)
        chain.append(Event(d["actor"], d["action"], d["subject"], d["decision"], d["reason"], trigger=d.get("trigger", ""),
                           run_id=d.get("run_id", ""), refs=refs, ts=ts))
    ok, count, head = True, 0, previous  # a day without events carries the head over
    if events:
        with open(path, encoding="utf-8") as f:
            ok, count, head = verify(f, start=previous)
        if not ok:
            raise RuntimeError(f"the sealed chain does not verify: {head}")
        bucket.blob(f"chains/{day}.jsonl").upload_from_filename(path, if_generation_match=0,
                                                                content_type="application/x-ndjson")
        os.remove(path)
    seal = {"day": day, "head": head, "events": count, "previousDay": previous_day, "previousHead": previous,
            "sealedAt": utcnow()}
    meta_blob.upload_from_string(json.dumps(seal, sort_keys=True), if_generation_match=0, content_type="application/json")
    return seal


def seal_through(bucket, last_day: str, workdir: str = "/tmp") -> list:
    """Seal every unsealed day up to ``last_day``, oldest first, so no day is skipped
    even when the snapshot didn't run (for example while the system was paused)."""
    sealed = sorted(b.name[len("chains/"):-len(".json")] for b in bucket.list_blobs(prefix="chains/") if b.name.endswith(".json"))
    if sealed:
        day = Date.fromisoformat(sealed[-1]) + timedelta(days=1)
    else:
        logged = sorted(p.rstrip("/").split("/")[-1] for p in _prefixes(bucket, "runs/"))
        if not logged:
            return []
        day = Date.fromisoformat(logged[0])
    seals = []
    while day.isoformat() <= last_day:
        seals.append(seal_day(bucket, day.isoformat(), workdir))
        day += timedelta(days=1)
    return seals


def _prefixes(bucket, prefix: str) -> list:
    blobs = bucket.list_blobs(prefix=prefix, delimiter="/")
    list(blobs)  # the prefixes are filled in as the listing is read
    return list(blobs.prefixes)


def yesterday(today: str) -> str:
    return (Date.fromisoformat(today) - timedelta(days=1)).isoformat()


def log_bucket_name(data_bucket: str) -> str:
    """The log bucket from the data bucket's name: both are ``<project>-<purpose>``."""
    explicit = os.environ.get("LC_DECISION_LOG_BUCKET")
    if explicit:
        return explicit
    if not data_bucket.endswith("-data"):
        raise ValueError(f"can't derive the decision log bucket from {data_bucket!r}")
    return data_bucket[: -len("-data")] + "-decision-log"


# ---- single events: admin actions, deploys, merges, Terraform applies, guards ----
# Everything that changes the system goes into the same chained log as the jobs' decisions (owner, 2026-11-22):
# one new run object per event (or per batch), sealed into the day's chain with the rest the next morning.

CORE = ("ts", "actor", "action", "subject", "decision", "reason", "trigger", "run_id", "refs")


def _ts(value) -> str:
    """An ISO UTC timestamp with milliseconds, as the jobs' events have, so the day's events sort by time."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        from datetime import datetime, timezone

        return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    text = str(value or "") or utcnow()
    if len(text) == 20 and text.endswith("Z"):  # 2026-11-22T01:02:03Z
        return text[:-1] + ".000Z"
    return text


def public_actor(actor: str) -> str:
    """Who acted, as the log shows it. The owner's email never enters the log, which becomes public: "owner"."""
    actor = str(actor or "").strip() or "unknown"
    return "owner" if actor == "owner" or actor.startswith("owner:") else actor


def to_event(record: dict) -> Event:
    """The log event for one record {ts, actor, action, subject, decision, reason, trigger?, run_id?, refs?, ...}.
    Other scalar fields go into refs. A decision outside the log's fixed set is kept in refs as ``outcome`` and
    logged as ``done``."""
    refs = dict(record.get("refs") or {})
    refs.update({k: v for k, v in sorted(record.items())
                 if k not in CORE and isinstance(v, SCALARS) and v is not None and v != ""})
    decision = str(record.get("decision") or "done")
    if decision not in DECISIONS:
        refs["outcome"], decision = decision, "done"
    reason = " ".join(str(record.get("reason") or "").split())[:500] or "no reason given"
    return Event(public_actor(record.get("actor")), str(record.get("action") or "acted").strip() or "acted",
                 " ".join(str(record.get("subject") or "").split()) or "the system", decision, reason,
                 trigger=str(record.get("trigger") or ""), run_id=str(record.get("run_id") or ""), refs=refs,
                 ts=_ts(record.get("ts")))


def chain_text(records) -> str:
    """The records as one chained run object (JSON lines), oldest first."""
    events, head = sorted((to_event(r) for r in records), key=lambda e: e.ts), GENESIS
    lines = []
    for event in events:
        event.seal(head)
        head = event.hash
        lines.append(event.to_line())
    return "".join(line + "\n" for line in lines)


def object_name(records, label: str = "") -> str:
    """``runs/<day>/<time>-<actor>-<label or random>.jsonl``, named by the first event, like a job run's object."""
    import secrets

    first = min(to_event(r).ts for r in records)
    actor = public_actor(min(records, key=lambda r: _ts(r.get("ts"))).get("actor"))
    safe = "".join(c if c.isalnum() or c in "-." else "-" for c in f"{actor}-{label or secrets.token_hex(4)}")
    return f"runs/{first[:10]}/{first.replace(':', '')}-{safe}.jsonl"


def write_events(bucket, records, label: str = "") -> str:
    """Write the records as one new run object in the log bucket (never over an existing one); its name."""
    records = list(records)
    if not records:
        raise ValueError("nothing to record")
    name = object_name(records, label)
    bucket.blob(name).upload_from_string(chain_text(records), content_type="application/x-ndjson", if_generation_match=0)
    return name
