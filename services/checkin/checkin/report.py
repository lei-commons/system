"""The daily check-in's judgement and report: pure functions over what the cloud recorded.

``judge`` turns the facts
(the day's cycle runs, their events, the trials, the GitHub workflows' outcomes, the network) into a verdict, the
issues, what recovered on its own, the recovery to start and what needs the owner. ``summary`` renders the short
lines of the owner's one email a day.

Everything here is counts, states, job and source names and error types: never a record, never an error's
message (it could quote a value), so the report is safe for the logs the session reads.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from lc_core import issues as issue_register
from lc_core import trial_checks
from lc_core.validity import counted as counted_days
from lc_core.validity import not_counted

IST = timezone(timedelta(hours=5, minutes=30))
# What a trial's row may carry from its quality summary (lc_ingest.quality): counts, register vocabulary and the
# few examples per kind (inside anomalyKinds, with lc_ingest.repair's value rules); never the report's sample.
PASSED_THROUGH = ("fill", "addressFill", "skipped", "statusWords", "legalForms", "numberShapes", "passed", "withheldFields",
                  "numberSchemes", "schemeShare")  # the last two only for a source declaring its number schemes
TRIAL_KEYS = ("records", "statusUnmapped", "mainShapeShare", "anomalies", "anomalyFirstSeen", "examples", "actions",
              "anomalousRecords", "anomalousPct") + PASSED_THROUGH
# A production run's anomaly event (lc_ingest.runner): kept whole on the source's row
ANOMALY_KEYS = ("mode", "records", "anomalousRecords", "anomalousPct", "withheldFields", "passed", "newKinds", "kinds")
KINDS_NAMED = 3  # a "not ready" line names at most this many anomaly kinds still in their fix window
OK, ATTENTION, FAILED = "ok", "attention", "failed"
LABEL_MAX = 900  # each emailed line stays under the log-based alert's label limit
OUTSIDE = ("refused", "unavailable")  # the source's doing, not ours (owner decision 2026-11-18)
SEVERITY = {OK: 0, ATTENTION: 1, FAILED: 2}


def ist(ts: str) -> str:
    """'2026-11-28T02:00:12Z' -> '07:30 IST' (times to the owner are in IST)."""
    if not ts:
        return "?"
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(IST).strftime("%H:%M IST")


def minutes(start: str, end: str):
    if not start or not end:
        return None
    a, b = (datetime.fromisoformat(t.replace("Z", "+00:00")) for t in (start, end))
    return round((b - a).total_seconds() / 60)


def _n(v) -> str:
    return f"{v:,}" if isinstance(v, int) else str(v)


def _span(m) -> str:
    return "?" if m is None else f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


def v3_outcome(events: list):
    """The build's last word on snapshot v3 (lc_publish.shadow): its v3-built or v3-dropped event, or None."""
    return next((e for e in reversed(events) if e.get("event") in ("v3-built", "v3-dropped")), None)


def _last(events: list, name: str):
    found = [e for e in events if e.get("event") == name]
    return found[-1] if found else None


def _worse(a: str, b: str) -> str:
    return a if SEVERITY[a] >= SEVERITY[b] else b


# ---- the parts of the day ---------------------------------------------------------------------------------------

def source_outcomes(facts: dict) -> list:
    """One row per production source: ok / recovered / failed / unavailable / refused, with the error type."""
    failed_jobs = set(facts.get("failed") or [])
    retried = {}
    for e in facts.get("workflowEvents", []):
        if e.get("event") == "source-failed":
            retried[e.get("job")] = retried.get(e.get("job"), 0) + 1
    rows = []
    for src in facts.get("sources", []):
        job = src["job"]
        events = facts.get("jobEvents", {}).get(job, [])
        fail = _last(events, "failed")
        denied = _last(events, "denied")
        if denied and (not fail or (denied.get("ts") or "") > (fail.get("ts") or "")):
            fail = {"error": "Denied", "rule": denied.get("rule")}  # the gateway refused the run's request
        row = {"id": src["id"], "job": job, "label": src.get("label") or src["id"], "tries": retried.get(job, 0) + 1}
        done = _last(events, "done")
        if done:
            row.update(new=done.get("new_records", 0), changed=done.get("existing_changed", 0), total=done.get("total"))
        unavailable = _last(events, "source-unavailable")
        if unavailable:
            # an announced outage, the site's maintenance notice, or an automatic hold's daily try finding it still down
            row["state"] = "unavailable"
            row.update({k: unavailable[k] for k in ("auto", "since", "until") if unavailable.get(k) is not None})
        elif job in failed_jobs:
            row["state"] = "refused" if fail and fail.get("refused") else "failed"
            row["error"] = (fail or {}).get("error") or "unknown"
            for k in ("status", "rule"):
                if fail and fail.get(k) is not None:
                    row[k] = fail[k]
        elif row["tries"] > 1:
            row.update(state="recovered", error=(fail or {}).get("error") or "an earlier try failed")
        else:
            row["state"] = "ok"
        found = _last(events, "anomalies")
        if found:
            # What the screen found (lc_ingest.repair). In measure mode (config/sources.yaml volume_guard.
            # anomalies_in_production) it is what would have been done: "measured, not applied".
            row["anomalies"] = {k: found[k] for k in ANOMALY_KEYS if k in found}
            row["anomalies"]["applied"] = found.get("mode") == "enforce"
            if not row["anomalies"]["applied"]:
                row["anomalies"]["label"] = "measured, not applied"
        for flag in ("held", "gleif-rekeyed", "mapping-upgrade", "bad-download", "download-failed"):
            if _last(events, flag):
                row.setdefault("flags", []).append(flag)
        held = _last(events, "held")
        if held and held.get("anomalousPct") is not None:
            row["heldAnomalousPct"] = held["anomalousPct"]  # enforce mode: too many anomalous records, data kept
        rows.append(row)
    return rows


def trial_quality(t: dict) -> dict:
    """A trial's quality summary: the latest ``quality`` event's, each key missing there taken from the bucket's
    trial-report.json. Only TRIAL_KEYS: never the report's sample of records."""
    event = (t.get("quality") or {}).get("quality") or {}
    stored = t.get("report") or {}
    return {k: event[k] if k in event else stored[k] for k in TRIAL_KEYS if k in event or k in stored}


def trial_outcomes(facts: dict, settings: dict = None) -> list:
    """Each trial: measured, failed or invalid, and whether the automatic part of the promotion checklist passes
    (docs/source-trials.md; lc_core.trial_checks with config/cycle.yaml checkin.trials: enough records, every
    status word mapped, one main number shape or the declared number schemes, at most max_anomalous_pct anomalous
    records, and no anomaly kind still inside its fix window). A measured trial's row also carries each kind's
    count, share, reason, action, first day, window day and examples, the withheld fields, and the fill rates, skip
    reasons, status words, legal forms, number shapes and (if declared) number schemes, so the daily fixer judges
    the rest of the checklist from the report."""
    trial_settings = {**trial_checks.DEFAULTS, **((settings or {}).get("trials") or {})}
    rows = []
    for t in facts.get("trials", []):
        row = {"id": t["id"], "job": t["job"]}
        validity = t.get("validity") or {}
        quality = trial_quality(t)
        # trials/<source>/validity.json (lc_core.validity): failedDays lists the failing UTC days with their class,
        # invalid the mark. Only days that aren't ours count towards the mark (owner, 2026-12-25).
        if validity.get("invalid"):
            row["state"] = "invalid"
        elif t.get("unavailable") is not None and not t.get("quality"):
            row.update(state="unavailable", **t["unavailable"])  # announced outage or automatic hold: not a failed day
        elif t.get("failedToday"):
            row.update(state="failed", error=t.get("error") or "unknown", failedDays=len(counted_days(validity)),
                       oursDays=len(not_counted(validity)), failure=t.get("failure") or {})
        elif quality.get("records") is not None:
            judged = trial_checks.judge(quality, trial_settings, today=facts.get("day"))
            row.update(state="measured", records=quality.get("records"), unmapped=quality.get("statusUnmapped"),
                       anomalies=sum((quality.get("anomalies") or {}).values()),  # the total, kept for older readers
                       anomalyKinds=judged["anomalyKinds"], mainShapeShare=quality.get("mainShapeShare"),
                       anomalousPct=judged["anomalousPct"], anomalousRecords=judged["anomalousRecords"],
                       touchedPct=judged["touchedPct"],
                       likelyMappingBug=judged["likelyMappingBug"], checks=judged["checks"], ready=judged["ready"],
                       new=bool(t.get("quality")), **{k: quality[k] for k in PASSED_THROUGH if k in quality})
        else:
            row["state"] = "waiting"
            if t.get("waitingFor"):
                row["waitingFor"] = t["waitingFor"]
        rows.append(row)
    return rows


def not_ready(t: dict, trial_settings: dict) -> str:
    """The failed checks of a measured trial, short: 'enoughRecords, anomalous 34% (max 30%), dissolved before
    incorporated 0.4%, fix day 2 of 3'. The kinds still in their fix window come last, at most KINDS_NAMED (the
    largest first), then 'and N more'."""
    parts = []
    for check, ok in t["checks"].items():
        if ok or check == "fixWindow":
            continue
        parts.append(f"anomalous {trial_checks.share(t.get('anomalousPct'))} (max {trial_checks.share(trial_settings['max_anomalous_pct'])})"
                     if check == "anomalous" and t.get("anomalousPct") is not None else check)
    waiting = [(k, v) for k, v in (t.get("anomalyKinds") or {}).items() if v.get("inWindow")]
    window = trial_settings["fix_window_days"]
    parts += [f"{k} {trial_checks.share(v.get('pct'))}, fix day {v.get('windowDay') or '?'} of {window}"
              for k, v in waiting[:KINDS_NAMED]]
    if len(waiting) > KINDS_NAMED:
        parts[-1] += f" and {len(waiting) - KINDS_NAMED} more"
    return ", ".join(parts)


def mapping_bug(t: dict, trial_settings: dict) -> str:
    """', likely a mapping bug (2.5% fixed, withheld or anomalous, over 1%)' when the screen touched too much."""
    if not t.get("likelyMappingBug"):
        return ""
    return (f", likely a mapping bug ({trial_checks.share(t.get('touchedPct'))} fixed, withheld or anomalous, over "
            f"{trial_checks.share(trial_settings['fixer_issue_pct'])})")


def github_outcomes(facts: dict, settings: dict) -> list:
    """Each expected GitHub workflow as it stands when the final check-in runs (GitHub's timer runs them hours
    after the cycle, often late, so they aren't waited for):

    - snapshot (the day's release): released, failed so far (GitHub tries again later), or not yet run;
    - verify: the newest verify, normally the previous night's, of the day before;
    - sync (a ledger): synced since the cycle ended, failed so far, or not yet run;
    - anything else (the network check): its newest run.
    """
    runs, rows = facts.get("githubRuns", []), []
    day = facts.get("day")
    cycle_end = max((r.get("end") or "" for r in facts.get("runs") or []), default="")
    for expected in settings.get("github", []):
        repo, workflow = expected.split(" ", 1)
        mine = [r for r in runs if r.get("repo") == repo and r.get("workflow") == workflow]
        if workflow == "snapshot":
            mine = [r for r in mine if r.get("date") == day and r.get("detail") != "not-built-yet"]
        elif workflow == "sync":
            mine = [r for r in mine if (r.get("ts") or "") > (cycle_end or "9")]
        elif mine:
            mine = mine[-1:]
        ok = [r for r in mine if r.get("conclusion") == "success"]
        failures = len(mine) - len(ok)
        row = {"repo": repo, "workflow": workflow, "runs": len(mine), "failures": failures}
        if ok:
            row.update(state="recovered" if failures else "ok", at=ok[-1].get("ts"),
                       detail=ok[-1].get("detail") if workflow != "verify" else f"{ok[-1].get('date')} verified")
        elif mine:
            row.update(state="failed", conclusion=mine[-1].get("conclusion"), at=mine[-1].get("ts"),
                       detail=f"{mine[-1].get('date')}" if workflow == "verify" else None)
        else:
            row["state"] = "not yet run"
        rows.append(row)
    return rows


def plan_recovery(facts: dict, settings: dict, now: datetime) -> dict:
    """Whether the check-in starts a run of the cycle now, and why (or why not). Used at the cycle's end and by
    the watchdog; the final check-in only reports what happened."""
    rec = settings.get("recovery") or {}
    cycle = facts.get("cycle") or {}
    missing = not facts.get("runs")
    stopped = cycle.get("stopped") or ""
    if not (missing or stopped):
        return {"start": False}
    why = "no cycle ran today" if missing else f"{stopped} stopped the cycle"
    latest = rec.get("latest_start_utc") or "00:00"
    reasons = []
    if not rec.get("enabled"):
        reasons.append("recovery is off (config/cycle.yaml)")
    if (facts.get("control") or {}).get("state") not in (None, "running"):
        reasons.append(f"the system is {facts['control']['state']}")
    if cycle.get("recovery"):
        reasons.append("this was already a recovery run")
    if facts.get("recoveriesToday", 0) >= rec.get("max_runs_per_day", 0):
        reasons.append(f"{facts.get('recoveriesToday', 0)} recovery run(s) already today")
    if now.strftime("%H:%M") > latest:
        reasons.append(f"past {latest} UTC: the next cycle catches up")
    if reasons:
        return {"start": False, "why": why, "notStarted": "; ".join(reasons)}
    return {"start": True, "why": why, "recovery": not missing}


def judge(facts: dict, settings: dict) -> dict:
    """The day, whole: verdict, issues, what recovered on its own, the check-in's actions and what needs the owner."""
    runs = facts.get("runs") or []
    sources, trials = source_outcomes(facts), trial_outcomes(facts, settings)
    github = github_outcomes(facts, settings)
    issues, recovered, needs, actions = [], [], [], []
    verdict = OK
    trial_settings = {**trial_checks.DEFAULTS, **(settings.get("trials") or {})}

    def flag(level, text, into=issues):
        nonlocal verdict
        verdict = _worse(level, verdict)
        into.append(text)

    first = runs[0] if runs else None
    final_run = runs[-1] if runs else None
    if not runs:
        flag(FAILED, "no daily cycle ran")
    for r in runs[1:]:
        actions.append(f"the check-in started a {'recovery' if r.get('recovery') else 'catch-up'} run at {ist(r.get('start'))} "
                       f"({r.get('why') or 'the day had not finished'})")
    if first and first.get("stopped"):
        if final_run is not first and not final_run.get("stopped") and final_run.get("state") != "ACTIVE":
            recovered.append(f"{first['stopped']} stopped the cycle; the recovery run built and loaded the day")
        else:
            flag(FAILED, f"{(final_run or first).get('stopped') or first['stopped']} failed: the day's snapshot and load didn't "
                         "finish (the day before's data is served)")
    rules = settings.get("issues")  # config/issues.yaml (lc_core.issues): a source that is down isn't our failure
    for s in sources:
        outside = s["state"] == "failed" and rules and issue_register.classify(
            {"component": "source", **{k: s.get(k) for k in ("state", "error", "status", "rule")}}, rules)["class"] == "outside"
        if outside:
            why = f"HTTP {s['status']}" if s.get("status") else s.get("rule") or s.get("error")
            flag(ATTENTION, f"{s['label']} was down or unreachable on all {s['tries']} tries ({s.get('error')}, {why}); it keeps "
                            "its last good data, and from the next cycle it is held: one try a day until it answers")
        elif s["state"] == "failed":
            flag(FAILED, f"{s['label']} failed after {s['tries']} tries ({s.get('error')}); it keeps its last good data and the next cycle tries again")
        elif s["state"] == "unavailable" and s.get("auto"):
            flag(ATTENTION, f"{s['label']} is still down (held since {s.get('since')}; one try today)")
        elif s["state"] in OUTSIDE:
            what = "was down for maintenance (nothing missed)" if s["state"] == "unavailable" else f"refused us (HTTP {s.get('status', '?')})"
            flag(ATTENTION, f"{s['label']} {what}")
        elif s["state"] == "recovered":
            recovered.append(f"{s['label']}: {s.get('error')} on the first try, fine on try {s['tries']}")
        for f in s.get("flags", []):
            if f == "held" and s.get("heldAnomalousPct") is not None:
                flag(ATTENTION, f"{s['label']}: held, {trial_checks.share(s['heldAnomalousPct'])} anomalous records "
                                f"(over {trial_checks.share(trial_settings['max_anomalous_pct'])}): the last good data is "
                                "kept; for the fixer and the owner")
            elif f in ("held", "mapping-upgrade"):
                flag(ATTENTION, f"{s['label']}: {f}")
        found = s.get("anomalies") or {}
        if found.get("newKinds"):
            # a new anomaly kind in production: traced in the ledger; the fixer traces its cause
            flag(ATTENTION, f"{s['label']}: new anomaly kind(s) {', '.join(found['newKinds'][:KINDS_NAMED])}"
                            + (f" and {len(found['newKinds']) - KINDS_NAMED} more" if len(found["newKinds"]) > KINDS_NAMED else "")
                            + (" (measured, not applied)" if not found.get("applied") else "") + ": for the fixer to trace")
    for t in trials:
        if t["state"] == "measured" and t.get("new") and t.get("ready"):
            needs.append(f"trial {t['id']} ready ({_n(t['records'])} records, {trial_checks.share(t.get('anomalousPct'))} "
                         f"anomalous): the fixer opens the promotion PR" + mapping_bug(t, trial_settings))
        elif t["state"] == "measured" and t.get("new"):
            needs.append(f"trial {t['id']} measured {_n(t['records'])} records; not ready: " + not_ready(t, trial_settings)
                         + mapping_bug(t, trial_settings))
        elif t["state"] == "failed":
            # Days of our own faults never count towards the invalid mark (lc_core.validity; owner, 2026-12-25).
            ours = f"; {t['oursDays']} day(s) of our own faults not counted" if t.get("oursDays") else ""
            day = (f"failing day {t['failedDays']} of 3" if t.get("failedDays")
                   else "no failed day counted" if t.get("oursDays") else "failing day ? of 3")
            flag(ATTENTION, f"trial {t['id']} failed ({t.get('error')}), {day}{ours}")
        elif t["state"] == "invalid":
            needs.append(f"trial {t['id']} is marked invalid: re-approve it on Data sources, or leave it")
    for g in github:
        name = f"{g['repo'].split('/', 1)[1]} {g['workflow']}"
        if g["state"] == "failed" and g["workflow"] == "verify":
            flag(FAILED, f"GitHub {name} of {g.get('detail')}: {g.get('conclusion')}")
        elif g["state"] == "failed" and g["workflow"] in ("snapshot", "sync"):
            flag(ATTENTION, f"GitHub {name}: {g['failures']} failed run(s) so far; GitHub tries again later today")
        elif g["state"] == "failed":
            flag(ATTENTION, f"GitHub {name}: last run {g.get('conclusion')}")
        elif g["state"] == "not yet run" and g["workflow"] == "verify":
            flag(ATTENTION, f"GitHub {name}: no run reported since yesterday")
        elif g["state"] == "recovered":
            recovered.append(f"GitHub {name}: {g['failures']} failed run(s), then succeeded")

    events = facts.get("jobEvents", {})
    dropped = (facts.get("nat") or {}).get("dropped")
    if dropped:
        flag(ATTENTION, f"Cloud NAT dropped {dropped} connections in 24 h")
    timings = _last(events.get("build-snapshot", []), "timings") or {}
    limit = (settings.get("timeouts") or {}).get("build-snapshot")
    if timings.get("total_s") and limit and timings["total_s"] > 0.8 * limit * 60:
        flag(ATTENTION, f"the build took {timings['total_s'] // 60} min, over 80% of its {limit} min limit")
    for job, name in (("build-snapshot", "dedi-failed"), ("dedi-check", "dedi-check-failed")):
        if _last(events.get(job, []), name):
            flag(ATTENTION, f"DeDi: {name}")
    v3 = v3_outcome(events.get("build-snapshot", []))
    if v3 and v3["event"] == "v3-dropped":
        flag(ATTENTION, f"snapshot v3 (shadow) was dropped for the day, v2 isn't affected: {v3.get('reason') or 'no reason given'}")
    stages = sorted({e.get("stage") or "cycle" for e in facts.get("workflowEvents", []) if e.get("event") == "checkin-failed"})
    if stages:
        flag(ATTENTION, f"the check-in couldn't run ({' and '.join(stages)} stage{'s' if len(stages) > 1 else ''})")
    parts = next((e for e in reversed(events.get("load-db", [])) if str(e.get("event", "")).startswith("parts-")), None)
    if parts and parts["event"] in ("parts-failed", "parts-stale"):
        flag(ATTENTION, "the sources' own parts weren't loaded, so the licence filter is off today; the directory itself isn't affected: "
             + (parts.get("error") or "see the load's log"))
    if facts.get("late"):
        flag(ATTENTION, "the day's own final check-in didn't run; this summary comes from the next day's watchdog")
    if facts.get("unavailable"):
        flag(ATTENTION, "could not read: " + ", ".join(sorted(facts["unavailable"])))
    for r in facts.get("recoveryNotStarted") or []:
        needs.append(f"{r['why']}, and no recovery run was started ({r['notStarted']}): the owner can run the cycle from the admin page")
    if (facts.get("control") or {}).get("state") not in (None, "running"):
        needs.append(f"the system is {facts['control']['state']}")
    return {"verdict": verdict, "issues": issues, "recovered": recovered, "needs": needs, "actions": actions,
            "sources": sources, "trials": trials, "github": github, "timings": timings,
            "built": _last(events.get("build-snapshot", []), "built") or {}}


def summary(facts: dict, judged: dict) -> dict:
    """The email: a subject and a few lines, each short enough for one alert label."""
    runs, built, events = facts.get("runs") or [], judged["built"], facts.get("jobEvents", {})
    loaded = _last(events.get("load-db", []), "loaded") or {}
    sealed = _last(events.get("build-snapshot", []), "log-sealed") or {}
    records = built.get("records")
    subject = f"lei-commons {facts.get('day', '')}: {judged['verdict'].upper()}" + (f" · {_n(records)} records" if records else "")
    if runs:
        start, end = runs[0].get("start"), runs[-1].get("end")
        line = f"{ist(start)} to {ist(end)} ({_span(minutes(start, end))})" + (f", {len(runs)} runs" if len(runs) > 1 else "")
    else:
        line = "no cycle ran"
    if built:
        line += (f"; snapshot {built.get('kind')}: +{_n(built.get('added', 0))} added, {_n(built.get('changed', 0))} changed, "
                 f"{_n(built.get('deleted', 0))} deleted; relationships {_n(built.get('relationships', 0))}")
    if judged["timings"].get("total_s"):
        line += f"; build {judged['timings']['total_s'] // 60} min"
    if loaded:
        line += f"; load {loaded.get('mode')} {loaded.get('seconds', '?')} s"
    if sealed.get("day"):
        line += f"; decision log sealed through {sealed['day']} ({sealed.get('events', '?')} events)"
    counts = {}
    for s in judged["sources"]:
        counts[s["state"]] = counts.get(s["state"], 0) + 1
    sources = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "none read"
    added = sum(s.get("new", 0) for s in judged["sources"])
    if added:
        sources += f"; {_n(added)} new records"
    for applied, label in ((True, "anomalous records not published"), (False, "anomalous records measured, not applied")):
        count = sum((s.get("anomalies") or {}).get("anomalousRecords") or 0 for s in judged["sources"]
                    if (s.get("anomalies") or {}).get("applied") is applied)
        if count:
            sources += f"; {_n(count)} {label}"
    trials ="; ".join(f"{t['id']} {t['state']}" + (f" {_n(t['records'])}" if t.get("records") is not None else "")
                       + (" (checks pass)" if t.get("ready") else "") for t in judged["trials"]) or "none"
    github = "; ".join(f"{g['repo'].split('/', 1)[1]} {g['workflow']} {g['state']}" + (f" ({g['detail']})" if g.get("detail") else "")
                       for g in judged["github"]) or "none expected"
    tally = facts.get("openIssues")
    other = (f"open issues {tally['open']}" + (" (" + ", ".join(f"{tally[c]} {c}" for c in ("owner", "ours", "outside")
                                                               if tally.get(c)) + ")" if tally["open"] else "") + "; "
             if tally else "")
    other += f"Cloud NAT dropped {(facts.get('nat') or {}).get('dropped', '?')} in 24 h"
    unmapped = facts.get("unmappedStatus")
    if unmapped is not None:
        other += f"; unmapped status words {len(unmapped)} ({_n(sum(unmapped.values()))} records)"
    v3 = v3_outcome(events.get("build-snapshot", []))
    if v3 and v3["event"] == "v3-built":
        other += f"; v3 (shadow) {v3.get('kind')}, {_n(v3.get('records', 0))} records as in v2"
    dedi = _last(events.get("dedi-check", []), "dedi-check-ok")
    other += "; DeDi check ok" if dedi else ""
    lines = {"subject": subject, "cycle": line, "issues": "; ".join(judged["issues"]) or "none",
             "recovered": "; ".join(judged["recovered"]) or "nothing needed recovering",
             "actions": "; ".join(judged["actions"]) or "none", "needs": "; ".join(judged["needs"]) or "nothing",
             "sources": sources, "trials": trials, "github": github, "other": other}
    return {k: (v if len(v) <= LABEL_MAX else v[:LABEL_MAX - 1] + "…") for k, v in lines.items()}
