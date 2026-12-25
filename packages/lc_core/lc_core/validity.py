"""Whether a source on trial is still worth trying (owner decisions 2026-11-22 and 2026-12-25; docs/source-trials.md).

"After few trials/tries across few days (say 3 days), if it is established that a particular data source is
invalid, then it must be marked so and not to be processed anymore. ... Allow admin to explicitly re-approve such
invalid ones. If so, it should be tried again over few days (say 3 days) and then if it is still erroring out,
mark again as "Invalid" with date and reason against that data source."

And (owner, 2026-12-25): issues caused by our own code must not eat into a trial's days.

A trial's job keeps ``validity.json`` beside its reports (``trials/<source>/``):

- every failed run records its UTC day in ``failedDays`` as ``{day, class, reason}`` (retries on the same day are
  one entry; the day counts if any of its failures counts). ``class`` says whose fault it was (``classify``):
  ``ours`` (our code or our gateway's own policy), ``outside`` (the source answered with an error or couldn't be
  reached), ``owner`` (a refusal or a missing credential) or ``unknown``. A successful run empties the list.
  Files written before the classes existed hold plain days; they are read as ``unknown``;
- only ``outside``, ``owner`` and ``unknown`` days count (``COUNTED``; unknown conservatively). A day of ours is
  kept, shown and logged (``trial-day-not-counted``), but never brings the mark closer: our faults are tracked as
  our issues in the issue register (lc_core.issues), which alerts the owner when one lasts, never charged to the
  source;
- on the day the counted days reach the threshold (``trials.invalid_after_failed_days`` in config/sources.yaml),
  the source is marked ``invalid`` with the date and the reason, and from then on its job stops at once;
- a fix restarts the count: a registry entry's ``trial_restart`` (lc_core.sources.trial_restart, set or bumped by
  the fix's pull request) differing from the one stored here drops every failed day recorded so far (``restart``;
  event ``trial-count-restarted``). That is how a fault of ours that looked like the source's (Florida's SFTP
  timeouts, 2026-12-24/25) gives the trial its days back. It never lifts an invalid mark: only the owner does;
- the owner re-approves an invalid source on the Data sources tab (action ``source-retry``, a fresh second-factor
  code), which writes an approval newer than the mark. The job then starts over with an empty count, so it gets
  the full number of days again, and is marked invalid again, with the new date and reason, if it still fails.
  Earlier marks are kept in ``history``.

The job, not the site, writes the mark, and only in the data bucket: jobs never write the owner's approvals, so a
job can never approve anything. The site reads both and shows the result (``state``).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

VALIDITY = "validity.json"
SOURCE_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,63}")  # as lc_ingest.trials
DEFAULT_FAILED_DAYS = 3
MAX_HISTORY = 20
MAX_TEXT = 300
MAX_REASON = 200
CLASSES = ("ours", "outside", "owner", "unknown")
COUNTED = ("outside", "owner", "unknown")  # a day of ours never counts towards invalid (owner, 2026-12-25)
UNCLASSIFIED = "recorded before failures were classified"


def validity_name(source: str) -> str:
    """``trials/<source>/validity.json`` in the data bucket; refuses anything that isn't a plain source id."""
    if not SOURCE_ID.fullmatch(source or ""):
        raise ValueError(f"not a source id: {source!r}")
    return f"trials/{source}/{VALIDITY}"


def _time(value):
    """An ISO time (with Z or an offset) as an aware datetime, or None."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ---- whose fault a failed day was -----------------------------------------------------------------------------

def classify(failure: dict | None, config: dict | None = None) -> str:
    """Whose fault a trial run's failure was: ours, outside, owner or unknown.

    ``failure`` is what the job recorded: ``error`` (an exception's type, or the label of a run that ended denied
    or held), and when known ``status`` (the source's HTTP answer), ``rule`` (the gateway's conduct rule),
    ``refused`` and ``outcome`` (denied, held). The issue register's rules decide (config/issues.yaml,
    lc_core.issues), the same rules the check-in classes the day's issue by, but only an explicit rule: a failure
    that only the register's catch-all matches is ``unknown`` here, and counts, so a fault nobody has named is never
    assumed to be ours. A ``class`` already on ``failure`` wins. A register that can't be read means ``unknown``."""
    failure = failure or {}
    if failure.get("class") in CLASSES:
        return failure["class"]
    error = "Denied" if failure.get("outcome") == "denied" else failure.get("error")
    outcome = {"component": "trial", "state": "failed", "error": error, "status": failure.get("status"),
               "rule": failure.get("rule"), "refused": failure.get("refused"), "outcome": failure.get("outcome")}
    try:
        from . import issues

        return issues.explicit_class(outcome, config or issues.load()) or "unknown"
    except Exception:  # noqa: BLE001 - conservative: an unclassified day counts
        return "unknown"


def entries(validity: dict | None) -> list:
    """The failed days as ``{day, class, reason}``, reading the old format (plain days) as unknown."""
    out = []
    for item in (validity or {}).get("failedDays") or []:
        if isinstance(item, dict):
            fault = item.get("class") if item.get("class") in CLASSES else "unknown"
            out.append({"day": str(item.get("day") or "")[:10], "class": fault, "reason": str(item.get("reason") or "")})
        else:
            out.append({"day": str(item)[:10], "class": "unknown", "reason": UNCLASSIFIED})
    return out


def counted(validity: dict | None) -> list:
    """The failed days that count towards invalid (outside, owner, unknown), as plain days."""
    return [e["day"] for e in entries(validity) if e["class"] in COUNTED]


def not_counted(validity: dict | None) -> list:
    """The failed days of ours: kept and shown, never counted."""
    return [e for e in entries(validity) if e["class"] not in COUNTED]


def _label(failure: dict) -> str:
    return str(failure.get("error") or "failed")[:80]


# ---- the job's side ------------------------------------------------------------------------------------------

def reapproved(validity: dict | None, decision: dict | None) -> bool:
    """Whether the owner approved the source after it was marked invalid."""
    mark = (validity or {}).get("invalid")
    if not mark or (decision or {}).get("status") != "approved":
        return False
    approved, marked = _time(decision.get("at")), _time(mark.get("at"))
    return bool(approved and marked and approved > marked)


def restart(validity: dict | None, marker: dict | None, *, now: str, source: str):
    """Before a trial run: (the validity, an event or None). ``marker`` is the registry's ``trial_restart``
    (lc_core.sources.trial_restart: {marker, why}). When it differs from the one stored, every failed day recorded
    so far is dropped and the new marker is stored, so a fix gets the trial fresh days. An invalid mark stays: only
    the owner lifts it (``gate``)."""
    current = dict(validity or {})
    if not marker or not marker.get("marker"):
        return current, None
    stored = (current.get("restart") or {}).get("marker")
    if stored == marker["marker"]:
        return current, None
    old = entries(current)
    current["failedDays"] = []
    current["restart"] = {"marker": marker["marker"], "why": str(marker.get("why") or "")[:MAX_TEXT], "at": now,
                          "dropped": len(old)}
    return current, {"event": "trial-count-restarted", "source": source, "marker": marker["marker"],
                     "previous": stored, "failedDays": len([e for e in old if e["class"] in COUNTED]),
                     "dropped": len(old)}


def gate(validity: dict | None, decision: dict | None, source: str):
    """Before a trial run: (may it run, the validity to write back, an event or None).

    Invalid and not re-approved since: it may not run. Re-approved since: the mark moves to the history and the
    count starts again. The validity is always written back, so the trial bucket's lifecycle rule (objects older
    than two days) never takes the mark of a source that is still in the registry.
    """
    current = dict(validity or {})
    mark = current.get("invalid")
    if not mark:
        return True, current, None
    if reapproved(current, decision):
        history = (list(current.get("history") or []) + [{**mark, "reapprovedAt": decision.get("at"),
                                                          "reapprovedBy": decision.get("by")}])[-MAX_HISTORY:]
        fresh = {"failedDays": [], "retrialSince": decision.get("at"), "history": history}
        if current.get("restart"):  # kept, or the same marker would restart the new count again
            fresh["restart"] = current["restart"]
        return True, fresh, {"event": "trial-retried", "source": source, "invalidSince": mark.get("at"),
                             "reapprovedAt": decision.get("at")}
    return False, current, {"event": "trial-invalid", "source": source, "since": mark.get("at"),
                            "why": "marked invalid; it runs again only once the owner re-approves it"}


def note(validity: dict | None, *, failed: bool, now: str, source: str, threshold: int = DEFAULT_FAILED_DAYS,
         failure: dict | None = None, config: dict | None = None):
    """After a trial run: (the validity to write, an event or None). ``now`` is an ISO UTC time; ``config`` the
    issue register's rules (config/issues.yaml), read when not given."""
    current = dict(validity or {})
    if not failed:
        current.update(failedDays=[], lastSuccess=now)
        return current, None
    failure = failure or {}
    fault = classify(failure, config)
    error = _label(failure)
    message = " ".join(str(failure.get("message") or "").split())[:MAX_TEXT]
    last = f"{error}: {message}" if message else error
    days, day = entries(current), str(now)[:10]
    entry = {"day": day, "class": fault, "reason": last[:MAX_REASON]}
    same = next((i for i, e in enumerate(days) if e["day"] == day), None)
    if same is None:
        days.append(entry)
    elif days[same]["class"] not in COUNTED and fault in COUNTED:
        days[same] = entry  # a day counts if any of its failures does
    current["failedDays"] = days
    current["lastFailure"] = {"at": now, "error": error, "message": message, "class": fault}
    if fault not in COUNTED:
        # Public logs: the class and the error's type only, never the message.
        return current, {"event": "trial-day-not-counted", "source": source, "class": fault, "error": error,
                         "why": "a fault of ours: tracked in the issue register, never charged to the source"}
    counting = counted(current)
    if len(counting) < max(1, int(threshold)) or current.get("invalid"):
        return current, None
    ours = [e["day"] for e in not_counted(current)]
    reason = (f"Failed on {len(counting)} separate days for reasons that weren't our own, with no successful run "
              f"between ({', '.join(counting)}).")
    if ours:
        reason += f" {len(ours)} more day(s) failed through our own faults and were not counted ({', '.join(ours)})."
    reason = f"{reason} Last error: {last}"[:MAX_TEXT + 300]
    current["invalid"] = {"at": now, "reason": reason, "failedDays": counting}
    # Public logs: counts and the error's type only, never the message.
    return current, {"event": "trial-invalidated", "source": source, "failedDays": len(counting), "error": error,
                     "class": fault}


# ---- the admin pages' side -----------------------------------------------------------------------------------

def state(validity: dict | None, decision: dict | None, threshold: int = DEFAULT_FAILED_DAYS) -> dict:
    """What the admin pages show: {state, at, reason, failedDays, notCounted, threshold, history, restart}.

    ``failedDays`` are the days that count (plain days); ``notCounted`` the days of ours ({day, class, reason}).
    ``state`` is ``invalid`` (marked and not re-approved since), ``retrying`` (re-approved after a mark; the job
    clears the mark on its next run), ``failing`` (failed days, counted or not) or ``ok``.
    """
    current = validity or {}
    mark = current.get("invalid")
    out = {"threshold": threshold, "failedDays": counted(current), "notCounted": not_counted(current),
           "history": list(reversed(current.get("history") or []))[:10], "retrialSince": current.get("retrialSince"),
           "restart": current.get("restart")}
    if mark and not reapproved(current, decision):
        return {**out, "state": "invalid", "at": mark.get("at"), "reason": mark.get("reason")}
    if mark:
        return {**out, "state": "retrying", "at": (decision or {}).get("at"), "reason": mark.get("reason"),
                "failedDays": [], "notCounted": []}
    if out["failedDays"] or out["notCounted"]:
        last = current.get("lastFailure") or {}
        return {**out, "state": "failing", "at": last.get("at"),
                "reason": f"{last.get('error')}: {last.get('message')}" if last.get("message") else last.get("error")}
    return {**out, "state": "ok", "at": current.get("lastSuccess"), "reason": None}
