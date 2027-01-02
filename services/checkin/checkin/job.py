"""The daily check-in, in the cloud (owner, 2026-11-28: "Check-in, any self-recovery, etc all should run on the
cloud itself"; one email, "absolutely the FINAL summary rather than any intermediate status", sent "when entire
daily cycle is fully completed", covering the cloud flows and the GitHub flows, and run some time after the regular
jobs so it "will never run in the middle" of them).

Three ways in, one email a day:

- ``--stage cycle`` (the cycle's step after all its work, also when the snapshot or the load failed;
  ``--execution``, ``--ended``, ``--failed``, ``--stopped``, ``--recovery`` describe it): decides on recovery and
  may start one run of the cycle. No email.
- ``--stage final`` (the cycle's last step, config/cycle.yaml final_after_minutes, 2 hours, after its work ended;
  same arguments): the day's one ``checkin-report``: the cycle and any recovery run, the trials, and the GitHub
  workflows as they stand (the day's release and ledger syncs if they have run, the previous night's verify). A
  log-based alert emails it to the owner (infra/terraform/checkin.tf). Quiet if the day was already summarised,
  or if this run's check-in started a recovery run: that run's own final check-in reports the day.
- ``--stage watchdog`` (late morning): a day with no cycle, or one that stopped without its check-in, gets a run;
  the day before gets its summary if it never went out. No email of its own beyond that late summary.

Read-only, apart from starting a run of the cycle (a decision, so it is in the decision log too).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

from lc_core import cycle as cycle_config
from lc_core import guard, issues, trial_checks
from lc_core.decisions import Recorder, log_bucket_name

from checkin import evidence, observe, report

COMPONENT = "job:checkin"
GITHUB_LOG = "lc-github-runs"  # where the scheduled GitHub workflows report their outcomes
WORKFLOW = "daily-cycle"
JOB_EVENTS = ("done", "already-done", "failed", "held", "source-unavailable", "bad-download", "download-recovered",
              "download-failed", "gleif-rekeyed", "mapping-upgrade", "quality", "trial-invalid", "trial-invalidated",
              "built", "timings", "log-sealed", "log-unsealed", "dedi-published", "dedi-failed", "loaded",
              "parts-filled", "parts-kept", "parts-waiting", "parts-stale", "parts-failed",
              "incremental-failed", "dedi-check-ok", "dedi-check-failed", "fallback-used", "busy", "halted",
              "recovery-started", "recovery-not-started", "checkin-cycle", "denied", "web-claims-run",
              "waiting-for-credential", "waiting-for-credential-access", "waiting-for-gateway", "anomalies",
              "v3-built", "v3-dropped", "v3-waiting")
WORKFLOW_EVENTS = ("source-failed", "trial-failed", "source-recovered-by-browser", "browser-fallback-failed",
                   "dedi-check-failed", "web-claims-failed", "checkin-failed")
# Only these fields of an event are kept: counts, states, names and error types, never a message.
KEEP = ("event", "source", "publish", "job", "round", "records", "total", "new_records", "existing_changed", "changes",
        "error", "refused", "status", "kind", "why", "date", "added", "changed", "deleted", "relationships", "mode",
        "seconds", "day", "events", "days", "quality", "total_s", "outcome", "repaired", "notStarted", "execution",
        "recovery", "reason", "stage",  # reason: the gateway's conduct rule or our own wording, never a page's text
        "rule", "auto", "since", "until",  # a denial's conduct rule; an automatic hold (lc_core.issues)
        "anomalousRecords", "anomalousPct", "withheldFields", "passed", "newKinds", "kinds",  # a run's anomalies (lc_ingest.repair)
        # the web-claims pilot's run: counts, and its last errors as type and status (web_claims ModelError.loggable)
        "modelCalls", "modelErrors", "fetchErrors", "stoppedBy", "lastErrorModel", "lastErrorFetch", "lastErrorDenied")


# The longest stdout line the logs keep as one structured entry. A longer line arrives as plain text, and then nothing
# that searches for the event finds it: not the daily email's alert, not the next check-in's "was the day reported?"
# test, not status.yml (2026-12-28: the day's checkin-report grew past it and was lost as text; a 62,910-byte report
# the day before was kept). Kept well under 64 KiB, the largest size seen to parse.
LOG_LINE_MAX = 60_000
LIST_KEPT = 5  # entries of a trial's vocabulary lists (legal forms, status words, shapes) kept when a line is trimmed


def _size(record: dict) -> int:
    return len(json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def fit(record: dict, limit: int = LOG_LINE_MAX) -> dict:
    """The record, small enough to stay one structured log entry. Only a report's ``details`` are trimmed, in steps
    from least to most useful (anomaly examples, then long vocabulary lists, then the trials' rows, then all
    details), and the steps taken are listed in ``trimmed``. The summary lines are never cut."""
    if _size(record) <= limit or not isinstance(record.get("details"), dict):
        return record
    out = json.loads(json.dumps(record))
    details, steps = out["details"], []
    trials = [t for t in details.get("trials") or [] if isinstance(t, dict)]

    def examples():
        for t in trials:
            for kind in (t.get("anomalyKinds") or {}).values():
                if isinstance(kind, dict):
                    kind.pop("examples", None)

    def lists():
        for t in trials:
            for key, value in list(t.items()):
                if isinstance(value, list) and len(value) > LIST_KEPT:
                    t[key] = value[:LIST_KEPT]

    def rows():
        details["trials"] = [{k: t.get(k) for k in ("id", "job", "state", "records", "anomalousPct", "checks")
                              if k in t} for t in trials]

    def everything():
        out["details"] = {}

    for name, step in (("anomaly examples", examples), ("long lists", lists), ("trial rows", rows),
                       ("all details", everything)):
        step()
        steps.append(name)
        out["trimmed"] = steps
        if _size(out) <= limit:
            break
    return out


def log(record: dict) -> None:
    print(json.dumps(fit(record), sort_keys=True, separators=(",", ":"), ensure_ascii=False), flush=True)


def _keep(payload: dict) -> dict:
    out = {k: payload[k] for k in KEEP if k in payload}
    for k in ("lastErrorModel", "lastErrorFetch", "lastErrorDenied"):
        if isinstance(out.get(k), str):
            out[k] = out[k][:80]
    if isinstance(out.get("error"), (dict, list)):  # a Workflows connector error: keep its kind only
        error = out["error"]
        out["error"] = (error.get("tags") or ["error"])[0] if isinstance(error, dict) else "error"
    return out


def _utc(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Cloud:
    """The reads (and the one write: starting a run of the cycle), as the check-in's own identity."""

    def __init__(self, project: str, region: str, buckets: dict):
        import google.auth
        from google.auth.transport.requests import AuthorizedSession
        from google.cloud import storage

        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        self.http = AuthorizedSession(credentials)
        self.storage = storage.Client(project=project)
        self.project, self.region, self.buckets = project, region, buckets
        self.workflow = f"https://workflowexecutions.googleapis.com/v1/projects/{project}/locations/{region}/workflows/{WORKFLOW}"

    def executions(self) -> list:
        r = self.http.get(f"{self.workflow}/executions", params={"view": "FULL", "pageSize": 10}, timeout=30)
        r.raise_for_status()
        return r.json().get("executions", [])

    def entries(self, query: str, limit: int = 3000) -> list:
        out, token = [], None
        while len(out) < limit:
            body = {"resourceNames": [f"projects/{self.project}"], "filter": query, "orderBy": "timestamp asc",
                    "pageSize": min(1000, limit - len(out))}
            if token:
                body["pageToken"] = token
            r = self.http.post("https://logging.googleapis.com/v2/entries:list", json=body, timeout=60)
            r.raise_for_status()
            data = r.json()
            out += data.get("entries", [])
            token = data.get("nextPageToken")
            if not token:
                break
        return out

    def bucket_json(self, bucket: str, name: str):
        blob = self.storage.bucket(self.buckets[bucket]).blob(name)
        return json.loads(blob.download_as_bytes()) if blob.exists() else None

    def read_issues(self) -> dict:
        """The issue register (lc_core.issues), {} before its first day."""
        return self.bucket_json("control", issues.OBJECT) or {}

    def write_issues(self, register: dict) -> None:
        self.write_control(issues.OBJECT, register)

    def write_control(self, name: str, data: dict) -> None:
        """The check-in may write only the issue register and its evidence in the control bucket (checkin.tf)."""
        blob = self.storage.bucket(self.buckets["control"]).blob(name)
        blob.upload_from_string(json.dumps(data, sort_keys=True, indent=1), content_type="application/json")

    def start_cycle(self, argument: dict) -> str:
        r = self.http.post(f"{self.workflow}/executions", json={"argument": json.dumps(argument)}, timeout=30)
        r.raise_for_status()
        return r.json().get("name", "").rsplit("/", 1)[-1]


def _argument(execution: dict) -> dict:
    try:
        return json.loads(execution.get("argument") or "null") or {}
    except ValueError:
        return {}


def _error(execution: dict) -> dict:
    payload = (execution.get("error") or {}).get("payload") or ""
    try:
        error = json.loads(payload) if payload else {}
    except ValueError:
        error = {}
    return error if isinstance(error, dict) else {}


def _stopped(execution: dict) -> str:
    """A run that ended FAILED or CANCELLED for a reason other than its sources: the step that stopped it."""
    if execution.get("state") not in ("FAILED", "CANCELLED") or _error(execution).get("code") == "sources-failed":
        return ""
    payload = (execution.get("error") or {}).get("payload") or ""
    return next((step for step in ("load-db", "build-snapshot") if step in payload), "the cycle")


def day_runs(executions: list, day: str) -> list:
    """The cycle's runs that started on ``day`` (UTC), oldest first."""
    out = []
    for x in sorted(executions, key=lambda x: x.get("startTime") or ""):
        if (x.get("startTime") or "")[:10] != day:
            continue
        arg = _argument(x)
        out.append({"name": x.get("name", "").rsplit("/", 1)[-1], "start": x.get("startTime"), "end": x.get("endTime"),
                    "state": x.get("state"), "stopped": _stopped(x), "recovery": bool(arg.get("recovery")),
                    "startedByCheckin": arg.get("started_by") == "checkin", "why": arg.get("why"),
                    "failed": _error(x).get("failed", []) if _error(x).get("code") == "sources-failed" else []})
    return out


class Facts:
    def __init__(self, cloud, now: datetime):
        self.cloud, self.now, self.unavailable = cloud, now, []

    def attempt(self, name, fn, default=None):
        try:
            return fn()
        except Exception as exc:  # named in the report, never a false "all good"
            self.unavailable.append(f"{name} ({type(exc).__name__})")
            return default


def _events_since(f: Facts, start: str, until: str) -> tuple:
    window = f'timestamp>="{start}" AND timestamp<"{until}"'
    jobs = f.attempt("the jobs' events", lambda: f.cloud.entries(
        f'resource.type="cloud_run_job" AND {window} AND ('
        + " OR ".join(f'jsonPayload.event="{e}"' for e in JOB_EVENTS) + ")"), []) or []
    grouped = {}
    for e in jobs:
        name = ((e.get("resource") or {}).get("labels") or {}).get("job_name", "")
        grouped.setdefault(name, []).append(_keep(e.get("jsonPayload") or {}) | {"ts": e.get("timestamp", "")})
    flow = f.attempt("the cycle's events", lambda: f.cloud.entries(
        f'resource.type="workflows.googleapis.com/Workflow" AND resource.labels.workflow_id="{WORKFLOW}" AND {window} AND ('
        + " OR ".join(f'jsonPayload.event="{e}"' for e in WORKFLOW_EVENTS) + ")"), []) or []
    return grouped, [_keep(e.get("jsonPayload") or {}) | {"ts": e.get("timestamp", "")} for e in flow]


def collect_day(cloud, day: str, now: datetime, sources: list, settings: dict, me: dict = None, executions=None) -> dict:
    """Everything the final summary needs about ``day``. ``me``: the run calling the final check-in (still running
    while it waits for it), with how it ended."""
    f = Facts(cloud, now)
    if executions is None:
        executions = f.attempt("the cycle's runs", cloud.executions, []) or []
    runs = day_runs(executions, day)
    for r in runs:
        if me and r["name"] == me["name"]:
            r.update(end=me["ended"] or r.get("end"), stopped=me["stopped"], failed=me["failed"],
                     state="FAILED" if me["stopped"] or me["failed"] else "SUCCEEDED")
    following = day_runs(executions, (datetime.fromisoformat(day) + timedelta(days=1)).strftime("%Y-%m-%d"))
    start = runs[0]["start"] if runs else f"{day}T00:00:00Z"
    until = following[0]["start"] if following else _utc(now)  # the day's events end where the next cycle begins
    job_events, flow_events = _events_since(f, start, until)
    facts = {"day": day, "now": _utc(now), "runs": runs, "jobEvents": job_events, "workflowEvents": flow_events,
             "cycle": runs[0] if runs else None, "failed": runs[-1]["failed"] if runs else [],
             "sources": [s for s in sources if s.get("stage") == "production"]}
    facts["recoveryNotStarted"] = [e for e in job_events.get("checkin", []) if e.get("event") == "recovery-not-started"]
    trials = []
    for p in sources:
        if p.get("stage") != "trial":
            continue
        events = job_events.get(p["job"], [])
        rep = f.attempt(f"{p['id']}'s trial report", lambda b=p["id"]: cloud.bucket_json("data", f"trials/{b}/trial-report.json"))
        trials.append({"id": p["id"], "job": p["job"],
                       "quality": next((e for e in reversed(events) if e.get("event") == "quality"), None),
                       "failedToday": any(e.get("event") == "trial-failed" and e.get("job") == p["job"] for e in flow_events)
                       or any(e.get("event") in ("failed", "denied") for e in events),
                       # an error type, or the gateway's refusal reason (a conduct rule, never a page's content)
                       "error": next(((e.get("error") or e.get("reason") or "")[:80] for e in reversed(events)
                                      if e.get("event") in ("failed", "denied")), None),
                       # the same failure's type, HTTP status and conduct rule, for the issue register's class
                       "failure": next(({k: e.get(k) for k in ("error", "status", "rule", "refused") if e.get(k) is not None}
                                        | ({"error": "Denied"} if e.get("event") == "denied" else {})
                                        for e in reversed(events) if e.get("event") in ("failed", "denied")), None),
                       "waitingFor": next((e["event"] for e in reversed(events) if e.get("event", "").startswith("waiting-for-")), None),
                       "unavailable": next(({k: e.get(k) for k in ("auto", "since", "until") if e.get(k) is not None}
                                            for e in reversed(events) if e.get("event") == "source-unavailable"), None),
                       # the report's sample stays in the bucket: only its summary counts and register vocabulary
                       # come here (report.TRIAL_KEYS), the fallback for a run whose quality event isn't in the window
                       "report": {k: rep[k] for k in report.TRIAL_KEYS if k in rep} if rep else None,
                       "validity": f.attempt(f"{p['id']}'s validity", lambda b=p["id"]: cloud.bucket_json("data", f"trials/{b}/validity.json"))})
    facts["trials"] = trials
    built = next((e for e in reversed(job_events.get("build-snapshot", [])) if e.get("event") == "built"), None)
    if built and built.get("date"):
        manifest = f.attempt("the snapshot's manifest", lambda: cloud.bucket_json("snapshots", f"{built['date']}/manifest.json"))
        if manifest:
            facts["unmappedStatus"] = {str(e["value"]): e["records"] for e in (manifest.get("stats") or {}).get("unmappedStatus", [])}
    runs_gh = f.attempt("the GitHub workflows' reports", lambda: cloud.entries(
        # from midday the day before: the previous night's verify (GitHub often starts it hours late)
        f'logName="projects/{cloud.project}/logs/{GITHUB_LOG}" AND timestamp>="{_utc(datetime.fromisoformat(day) - timedelta(hours=12))}"'), []) or []
    facts["githubRuns"] = [{k: (e.get("jsonPayload") or {}).get(k) for k in ("repo", "workflow", "conclusion", "run", "date", "detail")}
                           | {"ts": e.get("timestamp")} for e in runs_gh]
    nat = f.attempt("Cloud NAT's log", lambda: cloud.entries(
        f'resource.type="nat_gateway" AND jsonPayload.allocation_status="DROPPED" AND timestamp>="{_utc(now - timedelta(hours=24))}"', 1000))
    facts["nat"] = {"dropped": len(nat)} if nat is not None else {}
    facts["control"] = f.attempt("the control state", lambda: cloud.bucket_json("control", "state.json")) or {}
    facts["unavailable"] = f.unavailable
    return facts


def recover(cloud, facts: dict, settings: dict, now: datetime, record) -> dict:
    """Start one run of the cycle if the day needs it and the limits allow; record the decision either way."""
    plan = report.plan_recovery(facts, settings, now)
    if plan.get("start"):
        argument = {"started_by": "checkin", "recovery": bool(plan.get("recovery")), "why": plan["why"]}
        try:
            plan["execution"] = cloud.start_cycle(argument)
            record({"event": "recovery-started", "reason": plan["why"], "why": plan["why"], "execution": plan["execution"],
                    "recovery": argument["recovery"]})
        except Exception as exc:
            plan.update(start=False, notStarted=f"starting it failed ({type(exc).__name__})")
    if plan.get("why") and not plan.get("start"):
        record({"event": "recovery-not-started", "why": plan["why"], "notStarted": plan["notStarted"]})
    return plan


def stage_cycle(cloud, args, now, settings, record) -> dict:
    """The cycle's last step: recovery only (the final check-in reports the day)."""
    f = Facts(cloud, now)
    day = now.strftime("%Y-%m-%d")
    runs = day_runs(f.attempt("the cycle's runs", cloud.executions, []) or [], day)
    me = next((r for r in runs if r["name"] == args.execution), None) or {"name": args.execution}
    me.update(stopped=args.stopped or "", recovery=args.recovery == "true", failed=json.loads(args.failed or "[]"))
    facts = {"runs": runs or [me], "cycle": me, "recoveriesToday": sum(1 for r in runs if r["startedByCheckin"]),
             "control": f.attempt("the control state", lambda: cloud.bucket_json("control", "state.json")) or {}}
    plan = recover(cloud, facts, settings, now, record)
    entry = {"event": "checkin-cycle", "day": day, "execution": args.execution, "stopped": me["stopped"],
             "failed": me["failed"], "recovery": plan, "unavailable": f.unavailable}
    record(entry)
    return entry


def stage_watchdog(cloud, now, sources, settings, record) -> dict:
    """Late morning: a day with no cycle, or one that stopped without its own check-in, gets a run; and the day
    before, if its summary never went out (its cycle broke before its final check-in), gets it now."""
    f = Facts(cloud, now)
    day = now.strftime("%Y-%m-%d")
    executions = f.attempt("the cycle's runs", cloud.executions, []) or []
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if not f.unavailable and not any(r["state"] == "ACTIVE" for r in day_runs(executions, yesterday)):
        stage_final(cloud, now, sources, settings, record, day=yesterday, late=True, executions=executions)
    runs = day_runs(executions, day)
    checked = f.attempt("today's check-ins", lambda: cloud.entries(
        f'resource.type="cloud_run_job" AND resource.labels.job_name="checkin" AND jsonPayload.event="checkin-cycle" AND timestamp>="{day}T00:00:00Z"', 5), [])
    if f.unavailable or (runs and (checked or any(r["state"] == "ACTIVE" for r in runs) or not runs[-1]["stopped"])):
        entry = {"event": "checkin-watchdog", "day": day, "action": "none", "unavailable": f.unavailable}
        record(entry)
        return entry
    facts = {"runs": runs, "cycle": runs[-1] if runs else None, "recoveriesToday": sum(1 for r in runs if r["startedByCheckin"]),
             "control": f.attempt("the control state", lambda: cloud.bucket_json("control", "state.json")) or {}}
    plan = recover(cloud, facts, settings, now, record)
    entry = {"event": "checkin-watchdog", "day": day, "action": "recovery" if plan.get("start") else "none", "recovery": plan}
    record(entry)
    return entry


def stage_final(cloud, now, sources, settings, record, args=None, day=None, late=False, executions=None) -> dict:
    """The day's one summary: run by the cycle (``args``) final_after_minutes after all its work finished, or by the
    next day's watchdog (``late``) if it never ran. Quiet if the day was already summarised, or if the check-in
    started a recovery run after this one: that run's own final check-in reports the day."""
    f = Facts(cloud, now)
    if executions is None:
        executions = f.attempt("the cycle's runs", cloud.executions, []) or []
    me = None
    if args is not None and args.execution:
        me = {"name": args.execution, "ended": args.ended, "stopped": args.stopped or "",
              "failed": json.loads(args.failed or "[]")}
        mine = next((x for x in executions if x.get("name", "").endswith("/" + args.execution)), None)
        day = ((mine or {}).get("startTime") or args.ended or _utc(now))[:10]
    day = day or now.strftime("%Y-%m-%d")
    sent = f.attempt("the day's reports", lambda: cloud.entries(
        f'resource.type="cloud_run_job" AND resource.labels.job_name="checkin" AND jsonPayload.event="checkin-report" '
        f'AND jsonPayload.day="{day}" AND timestamp>="{day}T00:00:00Z"', 5), [])
    runs = day_runs(executions, day)
    later = [r for r in runs if me and r["startedByCheckin"] and r["name"] != me["name"]
             and (r["start"] or "") > next((x["start"] or "" for x in runs if x["name"] == me["name"]), "")]
    if sent or later or (late and f.unavailable):
        reason = ("the day's summary was sent" if sent else "a recovery run reports the day" if later
                  else "couldn't tell whether the day's summary was sent")
        entry = {"event": "checkin-quiet", "day": day, "reason": reason}
        record(entry)
        return entry
    facts = collect_day(cloud, day, now, sources, settings, me=me, executions=executions)
    facts["late"] = late
    judged = report.judge(facts, settings)
    register = track_issues(cloud, facts, judged, sources, settings, now, record)
    if register is not None:
        tally = issues.counts(register)
        judged["needs"] += [f"{a['label']}: {a['action']}" for a in register.get("alerts", [])]
        facts["openIssues"] = tally
    lines = report.summary(facts, judged)
    entry = {"event": "checkin-report", "day": day, "verdict": judged["verdict"], **lines,
             "details": {k: judged[k] for k in ("sources", "trials", "github", "timings")}
             | {"runs": facts["runs"], "unmappedStatus": facts.get("unmappedStatus"), "nat": facts.get("nat"),
                "late": late, "unavailable": facts.get("unavailable")}}
    record(entry)
    return entry


def track_issues(cloud, facts: dict, judged: dict, sources: list, settings: dict, now: datetime, record):
    """The issue register (lc_core.issues): fold the day into it, write it back, log what changed (the decision log
    keeps the openings, closings and holds), and say once which issues the owner should hear about. Returns the
    register with the day's ``alerts``, or None if it couldn't be read (then nothing is written: an unread register
    is never overwritten)."""
    rules = settings.get("issues")
    if not rules:
        return None
    try:
        register = cloud.read_issues()
    except Exception as exc:  # noqa: BLE001
        record({"event": "issue-register-failed", "stage": "read", "error": type(exc).__name__})
        facts.setdefault("unavailable", []).append(f"the issue register ({type(exc).__name__})")
        return None
    seen = observe.observations(facts, judged, sources)
    register, events, alerts = issues.update(register, seen, facts["day"], rules, _utc(now))
    write_evidence(cloud, register, facts, now, record)
    try:
        cloud.write_issues(register)
    except Exception as exc:  # noqa: BLE001
        record({"event": "issue-register-failed", "stage": "write", "error": type(exc).__name__})
        facts.setdefault("unavailable", []).append(f"the issue register, writing ({type(exc).__name__})")
        return None
    for event in events:
        record(event)
    tally = issues.counts(register)
    # Counts, classes, states and keys (a part and an error type): safe for any log (status.yml prints them).
    record({"event": "issue-register", "day": facts["day"], "counts": tally, "holds": sorted(register.get("holds", {})),
            "issues": [{k: i.get(k) for k in ("key", "class", "state", "daysSeen", "firstSeen", "held")}
                       for i in issues.open_issues(register)]})
    if alerts:  # emailed by its own log-based alert (infra/terraform/checkin.tf), the day they arise
        items = "; ".join(f"{a['label']} ({a['class']}, {a['daysSeen']} day(s)): {a['action']}" for a in alerts)
        record({"event": "issues-need-owner", "day": facts["day"], "count": len(alerts),
                "subject": f"lei-commons {facts['day']}: {len(alerts)} issue(s) need action",
                "items": items if len(items) <= report.LABEL_MAX else items[:report.LABEL_MAX - 1] + "…"})
    return {**register, "alerts": alerts}


def write_evidence(cloud, register: dict, facts: dict, now: datetime, record) -> int:
    """Each issue open today gets its evidence for the day, issues/<key>/<day>.json (evidence.py, docs/issues.md): the
    issue, its job's events of the day and the exception's frames, scrubbed. The register notes the path. Never
    raises: evidence that can't be gathered is logged and the register is still written."""
    day, written = facts["day"], 0
    runs = facts.get("runs") or []
    start = runs[0]["start"] if runs and runs[0].get("start") else f"{day}T00:00:00Z"
    for issue in issues.open_issues(register):
        if issue.get("lastSeen") != day:
            continue
        name = issues.evidence_name(issue["key"], day)
        try:
            entries = []
            if issue.get("job"):
                entries = cloud.entries(f'resource.type="cloud_run_job" AND resource.labels.job_name="{issue["job"]}" '
                                        f'AND timestamp>="{start}" AND timestamp<"{_utc(now)}"', 1500)
            cloud.write_control(name, evidence.bundle(issue, entries, KEEP + ("message",), day))
            issue["evidence"] = name
            written += 1
        except Exception as exc:  # noqa: BLE001  (once: e.g. no write access before the bootstrap rerun)
            record({"event": "issue-evidence-failed", "key": issue["key"], "error": type(exc).__name__})
            break
    return written


def parse(argv=None):
    ap = argparse.ArgumentParser(description="The daily check-in")
    ap.add_argument("--stage", choices=("cycle", "watchdog", "final"), default="cycle")
    ap.add_argument("--execution", default="")
    ap.add_argument("--ended", default="", help="when the calling run's work ended (ISO time)")
    ap.add_argument("--failed", default="[]")
    ap.add_argument("--stopped", default="")
    ap.add_argument("--recovery", default="false")
    return ap.parse_args(argv)


def run(cloud, args, now: datetime, sources: list, settings: dict, record=log) -> dict:
    if args.stage == "final":
        return stage_final(cloud, now, sources, settings, record, args=args)
    if args.stage == "watchdog":
        return stage_watchdog(cloud, now, sources, settings, record)
    return stage_cycle(cloud, args, now, settings, record)


def main(argv=None) -> int:
    from google.cloud import storage
    from lc_core.sources import pipelines

    args = parse(argv)
    s = cycle_config.load()
    settings = {**s["checkin"], "timeouts": s["timeout_minutes"], "dedi_check_utc": s["dedi_check_utc"],
                "issues": issues.load(),
                # the trial gate's max_anomalous_pct is the volume guard's (config/sources.yaml)
                "trials": trial_checks.with_guard(s["checkin"]["trials"], guard.load())}
    if not settings["enabled"]:
        log({"event": "checkin-disabled"})
        return 0
    bucket = os.environ["LC_DATA_BUCKET"]
    cloud = Cloud(os.environ["LC_PROJECT"], os.environ["LC_REGION"],
                  {"data": bucket, "snapshots": os.environ["LC_SNAPSHOT_BUCKET"],
                   "control": os.environ["LC_CONTROL_STATE_URI"].split("/")[2]})
    record = Recorder(COMPONENT, log)
    try:
        run(cloud, args, datetime.now(timezone.utc), pipelines(), settings, record=record)
    finally:
        record.write(storage.Client().bucket(log_bucket_name(bucket)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
