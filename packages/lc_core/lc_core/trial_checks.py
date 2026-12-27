"""The anomaly vocabulary and the automatic part of a trial's promotion checklist (docs/source-trials.md
"Promotion: once"): one rule for lc_ingest.repair, the daily check-in's report and the admin pages.

The policy (owner, 2026-12-26): every record going into production is screened, strictly, on trial and in
production alike. Each detector either passes a record, repairs a field, withholds a field (left blank, with its
reason, when it can't be repaired) or marks the record **anomalous**: a record that is never published, and is
kept with its reasons in the source's private anomaly ledger for the fixer and the owner to trace.

The trial gate: measured, at least ``min_records`` records, every status word mapped, one main number shape (or, for
a source declaring its number schemes in config/sources.yaml, MAIN_SHAPE_PCT of the numbers matching one), at most
``max_anomalous_pct`` anomalous records (config/sources.yaml volume_guard, the same share that holds a production
run), and no anomaly kind still inside its fix window (``fix_window_days`` from the day the kind first appeared, for
the fixer to trace it and fix the mapping). Fields repaired or withheld and records found anomalous above
``fixer_issue_pct`` of the records are likely a mapping bug: the check-in says so even after the window.
"""

from __future__ import annotations

from datetime import date

DEFAULTS = {"min_records": 100, "fix_window_days": 3, "fixer_issue_pct": 1.0, "max_anomalous_pct": 30.0}
MAIN_SHAPE_PCT = 95  # the registration numbers' main shape (or their declared schemes) covers at least this share

# What a detector does with a record (lc_ingest.repair).
REPAIRED, WITHHELD, ANOMALOUS, PASSED = "repaired field", "withheld field", "anomalous record", "passed"
ACTIONS = (REPAIRED, WITHHELD, ANOMALOUS, PASSED)

CONTACT = "contact-like value (email or phone)"
REPEATED_ID = "directory ID repeated in the file"
SAME_NAME = "same name, country, postcode and register number as an earlier record"
LONG_NAME = "name longer than 250 characters"
REQUIRED = "required field missing"
DATE_FIELDS = ("incorporationDate", "dissolutionDate")
DATE_KINDS = tuple(f"{field} {what}" for field in DATE_FIELDS
                   for what in ("not a date", "in the future", "before 1600")) + ("dissolved before incorporated",)
NAME_KINDS = ("name shorter than 2 characters", "name without letters",
              "name with undecodable characters (wrong encoding?)", "name holding a web address", LONG_NAME)
# Every anomaly kind, with the reason in words the fixer and the owner read.
REASONS = {
    CONTACT: "looked like an email address or a phone number, which is never published (it may be a person's)",
    **{f"{field} not a date": f"the {field} couldn't be read as a date" for field in DATE_FIELDS},
    **{f"{field} in the future": f"the {field} is after the day of the run" for field in DATE_FIELDS},
    **{f"{field} before 1600": f"the {field} is before 1600" for field in DATE_FIELDS},
    "dissolved before incorporated": "the dissolution date comes before the incorporation date",
    "name shorter than 2 characters": "the legal name is empty or a single character",
    "name without letters": "the legal name has no letters",
    "name with undecodable characters (wrong encoding?)": "the legal name holds characters that couldn't be decoded",
    "name holding a web address": "the legal name holds a web address",
    LONG_NAME: "the legal name is longer than 250 characters, even with its spaces collapsed and joined names split",
    REPEATED_ID: "the directory ID was already written in this run (the first record is kept)",
    SAME_NAME: "an earlier record has the same name, country, postcode and register number (or both have none)",
    REQUIRED: "a required field is missing: a usable legal name, a directory ID, and a jurisdiction or country",
}
KINDS = tuple(REASONS)
# Kinds whose examples carry the offending value (cut to 60 characters): dates and name shapes only. Never a
# contact-like value, never an address.
EXAMPLE_KINDS = DATE_KINDS + NAME_KINDS
EXAMPLE_CHARS = 60


class TrialChecksError(ValueError):
    pass


def _number(section: dict, key: str, low, high, whole: bool):
    value = section.get(key, DEFAULTS[key])
    kinds = (int,) if whole else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds) or not low <= value <= high:
        raise TrialChecksError(f"checkin.trials.{key} must be a {'whole number' if whole else 'number'} from {low} to {high}")
    return value if whole else float(value)


def settings(section) -> dict:
    """Validated ``checkin.trials`` (config/cycle.yaml); DEFAULTS for anything left out. ``max_anomalous_pct`` comes
    from config/sources.yaml volume_guard (lc_core.guard), merged in by the reader."""
    section = section or {}
    if not isinstance(section, dict):
        raise TrialChecksError("checkin.trials must be a mapping")
    unknown = sorted(set(section) - set(DEFAULTS) | ({"max_anomalous_pct"} & set(section)))
    if unknown:
        raise TrialChecksError(f"checkin.trials: unknown setting(s) {', '.join(unknown)} (max_anomalous_pct is in "
                               "config/sources.yaml volume_guard)")
    return {"min_records": _number(section, "min_records", 0, 10_000_000, True),
            "fix_window_days": _number(section, "fix_window_days", 1, 60, True),
            "fixer_issue_pct": _number(section, "fixer_issue_pct", 0, 100, False)}


def with_guard(trial_settings: dict, guard_settings=None) -> dict:
    """The trial settings with the guard's max_anomalous_pct (lc_core.guard.GuardSettings), defaults if unread."""
    out = {**DEFAULTS, **(trial_settings or {})}
    if guard_settings is not None:
        out["max_anomalous_pct"] = float(guard_settings.max_anomalous_pct)
    return out


def _day(value):
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def anomaly_kinds(quality: dict, today, window: int) -> dict:
    """{kind: {count, pct, reason, action, actions, firstSeen, windowDay, inWindow, examples?}}, largest first.
    ``count``: records showing the kind (before any fix); ``actions``: what was done, {action: n}; ``action``: the
    most common. ``inWindow``: seen for no more than ``window`` days (a kind whose first day isn't known yet counts
    as inside), so the fixer may still fix its mapping."""
    records = quality.get("records") or 0
    first = quality.get("anomalyFirstSeen") or {}
    examples = quality.get("examples") or {}
    actions = quality.get("actions") or {}
    today = _day(today)
    out = {}
    for kind, count in sorted((quality.get("anomalies") or {}).items(), key=lambda kv: (-kv[1], kv[0])):
        if not count:
            continue
        done = {a: n for a, n in (actions.get(kind) or {}).items() if n}
        seen = _day(first.get(kind))
        day = (today - seen).days + 1 if seen and today else None
        row = {"count": count, "pct": round(100.0 * count / records, 4) if records else None,
               "reason": REASONS.get(kind, "a check this code doesn't describe yet"),
               "action": max(done, key=lambda a: (done[a], a)) if done else None, "actions": done,
               "firstSeen": seen.isoformat() if seen else None, "windowDay": day,
               "inWindow": day is None or day <= window}
        if examples.get(kind):
            row["examples"] = [dict(e) for e in examples[kind][:3]]
        out[kind] = row
    return out


def judge(quality: dict, trial_settings: dict = None, today=None) -> dict:
    """The automatic checks of a measured trial: measured, enoughRecords, statusUnmapped, oneNumberShape, anomalous
    (at most max_anomalous_pct of the records) and fixWindow (no kind still inside its window); ``ready`` when all
    pass. ``touchedPct``: fields repaired or withheld and records found anomalous, as a share of the records;
    ``likelyMappingBug`` when over fixer_issue_pct."""
    s = {**DEFAULTS, **(trial_settings or {})}
    records = quality.get("records")
    n = records if isinstance(records, int) and not isinstance(records, bool) else 0
    kinds = anomaly_kinds(quality, today or date.today(), s["fix_window_days"])
    shape, anomalous = quality.get("mainShapeShare"), quality.get("anomalousPct")
    schemes = quality.get("schemeShare") if quality.get("numberSchemes") else None
    touched = sum(n_ for kind in (quality.get("actions") or {}).values() for a, n_ in kind.items() if a != PASSED)
    touched_pct = round(100.0 * touched / n, 4) if n else 0.0
    number = (int, float)

    def at_least(value, low):
        return isinstance(value, number) and not isinstance(value, bool) and value >= low

    checks = {"measured": records is not None,
              "enoughRecords": n >= s["min_records"],
              "statusUnmapped": quality.get("statusUnmapped") == 0,
              # one main shape, or (a source declaring its number schemes) that share matching one of them
              "oneNumberShape": at_least(shape, MAIN_SHAPE_PCT) or at_least(schemes, MAIN_SHAPE_PCT),
              # a report from before this rule has no share yet: not judged as passing
              "anomalous": isinstance(anomalous, number) and not isinstance(anomalous, bool) and anomalous <= s["max_anomalous_pct"],
              "fixWindow": not any(k["inWindow"] for k in kinds.values())}
    return {"checks": checks, "anomalyKinds": kinds, "ready": all(checks.values()), "anomalousPct": anomalous,
            "anomalousRecords": quality.get("anomalousRecords"), "withheldFields": quality.get("withheldFields") or {},
            "touchedPct": touched_pct, "likelyMappingBug": touched_pct > s["fixer_issue_pct"]}


def share(pct) -> str:
    """A percentage for a short line: '0.4%', '0.013%', '<0.001%'."""
    if pct is None:
        return "?%"
    if pct == 0:
        return "0%"
    if pct < 0.001:
        return "<0.001%"
    places = 1 if pct >= 1 else 2 if pct >= 0.1 else 3
    return f"{round(pct, places):g}%"
