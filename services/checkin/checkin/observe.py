"""The day as observations for the issue register (lc_core.issues): one per part of the system, ok or failing.

Only persistent problems fail (owner, 2026-12-25): a source still failing after all the day's tries, a step still
stopped after any recovery run. A source that recovered on a later try is ok here; the email counts it.

Built from what the final check-in already gathered and judged (report.judge), so the register and the email
never disagree. A part with nothing to say today (a trial waiting for its owner's download, a GitHub workflow
not run yet) gives no observation: its issue, if any, stays as it was. Counts, states and error types only.
"""

from __future__ import annotations


def _ok(component: str, subject: str, label: str = None) -> dict:
    return {"scope": f"{component}:{subject}", "component": component, "subject": subject, "label": label or subject,
            "ok": True}


def _failing(component: str, subject: str, label: str = None, detail: dict = None, **outcome) -> dict:
    return {"scope": f"{component}:{subject}", "component": component, "subject": subject, "label": label or subject,
            "ok": False, "detail": {k: v for k, v in (detail or {}).items() if v is not None},
            **{k: v for k, v in outcome.items() if v is not None}}


def _last(events: list, name: str):
    found = [e for e in events if e.get("event") == name]
    return found[-1] if found else None


def observations(facts: dict, judged: dict, sources: list) -> list:
    """``sources``: the registry's pipelines (id, job, image, stage), for the image that decides whether a source's
    job honours an automatic hold."""
    image = {s["id"]: s.get("image") for s in sources}
    out = []
    for s in judged.get("sources", []):
        sid, label = s["id"], s.get("label")
        if s["state"] in ("ok", "recovered"):  # a later try worked: not an issue (the email counts it as recovered)
            out.append(_ok("source", sid, label))
        else:
            out.append(_failing("source", sid, label, {"tries": s.get("tries"), "since": s.get("since"), "until": s.get("until")},
                                state="failed" if s["state"] == "refused" else s["state"], error=s.get("error"),
                                status=s.get("status"), rule=s.get("rule"), refused=True if s["state"] == "refused" else None,
                                auto=s.get("auto"), job=s.get("job"), image=image.get(sid)))
    for t in judged.get("trials", []):
        tid, state = t["id"], t["state"]
        if state == "measured":
            out.append(_ok("trial", tid))
            if t.get("unmapped"):
                out.append(_failing("quality", tid, None, {"statusUnmapped": t["unmapped"]}, state="unmapped", error="statusUnmapped"))
            elif t.get("unmapped") == 0:
                out.append(_ok("quality", tid))
        elif state == "failed":
            f = t.get("failure") or {}
            out.append(_failing("trial", tid, None, {"failedDays": t.get("failedDays")}, state="failed",
                                error=f.get("error") or t.get("error"), status=f.get("status"), rule=f.get("rule"),
                                refused=f.get("refused"), job=t.get("job"), image=image.get(tid)))
        elif state == "invalid":
            out.append(_failing("trial", tid, None, state="invalid", job=t.get("job")))
        elif state == "unavailable":
            out.append(_failing("trial", tid, None, {"since": t.get("since"), "until": t.get("until")}, state="unavailable",
                                auto=t.get("auto"), job=t.get("job"), image=image.get(tid)))
        elif state == "waiting" and t.get("waitingFor"):
            out.append(_failing("trial", tid, None, state="waiting", waiting=t["waitingFor"], job=t.get("job")))
    unmapped = facts.get("unmappedStatus")
    if unmapped:
        out.append(_failing("quality", "snapshot", "the snapshot's status words",
                            {"words": len(unmapped), "records": sum(unmapped.values())}, state="unmapped", error="statusUnmapped"))
    elif unmapped is not None:
        out.append(_ok("quality", "snapshot", "the snapshot's status words"))
    events = facts.get("jobEvents", {})
    run = _last(events.get("web-claims", []), "web-claims-run")
    if run:
        if run.get("outcome") in ("done", "progress") and not run.get("modelErrors") and not run.get("fetchErrors"):
            out.append(_ok("web-claims", "pilot", "the web-claims pilot"))
        else:
            out.append(_failing("web-claims", "pilot", "the web-claims pilot",
                                {k: run.get(k) for k in ("modelCalls", "modelErrors", "fetchErrors", "stoppedBy",
                                                         "lastErrorModel", "lastErrorFetch")},
                                outcome=run.get("outcome"), error=run.get("outcome"), job="web-claims"))
    runs = facts.get("runs") or []
    if not runs:
        out.append(_failing("cycle", "daily", "the daily cycle", state="missing", error="no-cycle"))
    else:
        out.append(_ok("cycle", "daily", "the daily cycle"))
        final = runs[-1]
        for step in ("build-snapshot", "load-db", "the cycle"):
            subject = step.replace("the cycle", "steps")
            if final.get("stopped") == step:  # still stopped after any recovery run
                out.append(_failing("cycle", subject, step, state="failed", error="stopped",
                                    job=step if step != "the cycle" else None))
            elif final.get("state") != "ACTIVE" or final.get("end"):
                out.append(_ok("cycle", subject, step))
    for job, name in (("build-snapshot", "dedi-failed"), ("dedi-check", "dedi-check-failed")):
        if _last(events.get(job, []), name):
            out.append(_failing("dedi", job, f"DeDi ({job})", state="failed", error=name, job=job))
        elif events.get(job):
            out.append(_ok("dedi", job, f"DeDi ({job})"))
    from .report import v3_outcome

    v3 = v3_outcome(events.get("build-snapshot", []))  # in shadow beside v2: nothing reads it, but a drop breaks its run
    if v3 and v3["event"] == "v3-dropped":
        out.append(_failing("v3", "build-snapshot", "snapshot v3 (shadow)", state="failed", error="v3-dropped", job="build-snapshot"))
    elif v3:
        out.append(_ok("v3", "build-snapshot", "snapshot v3 (shadow)"))
    stages = sorted({e.get("stage") or "cycle" for e in facts.get("workflowEvents", []) if e.get("event") == "checkin-failed"})
    for stage in ("cycle", "final"):
        if stage in stages:
            out.append(_failing("checkin", stage, f"the check-in ({stage} stage)", state="failed", error="checkin-failed",
                                job="checkin"))
    if facts.get("recoveryNotStarted"):
        out.append(_failing("checkin", "recovery", "self-recovery", state="recovery-not-started"))
    if facts.get("unavailable"):
        out.append(_failing("checkin", "reads", "the check-in's reads", {"unreadable": len(facts["unavailable"])},
                            state="failed", error="unreadable", job="checkin"))
    else:
        out.append(_ok("checkin", "reads", "the check-in's reads"))
    for g in judged.get("github", []):
        subject = f"{g['repo'].split('/', 1)[-1]}-{g['workflow']}"
        if g["state"] in ("ok", "recovered"):
            out.append(_ok("github", subject, f"GitHub {g['repo'].split('/', 1)[-1]} {g['workflow']}"))
        elif g["state"] == "failed" and g["workflow"] not in ("snapshot", "sync"):  # those: GitHub tries again later
            out.append(_failing("github", subject, f"GitHub {g['repo'].split('/', 1)[-1]} {g['workflow']}",
                                {"failures": g.get("failures")}, state="failed", error=g.get("conclusion") or "failure",
                                workflow=g["workflow"]))
    dropped = (facts.get("nat") or {}).get("dropped")
    if dropped:
        out.append(_failing("network", "nat", "Cloud NAT", {"dropped": dropped}, state="failed", error="nat-dropped"))
    elif dropped == 0:
        out.append(_ok("network", "nat", "Cloud NAT"))
    return out
