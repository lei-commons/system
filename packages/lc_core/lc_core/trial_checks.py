"""The automatic part of a trial's promotion checklist (docs/source-trials.md "Promotion: once"), judged from the
trial's quality summary (lc_ingest.quality): one rule for the daily check-in's report and the admin Trials tab.

The tolerances live in config/cycle.yaml ``checkin.trials`` (owner, 2026-12-26: the daily fixer analyses each
trial from the check-in's report and moves it forward, so anomalies are judged per kind, not summed to zero):

- ``min_records``: a trial that measured fewer records can't pass automatically;
- ``anomaly_tolerance_pct``: the share of records (percent) each anomaly kind may reach and still pass. A kind
  not listed is allowed none, and the HARD_ZERO kinds may never be given a tolerance.

Counts and percentages only: nothing here ever sees a record.
"""

from __future__ import annotations

DEFAULT_MIN_RECORDS = 100
MAIN_SHAPE_PCT = 95  # the registration numbers' main shape covers at least this share
# Never tolerated: contact details could be personal data (constitution Article 3), a repeated directory ID breaks
# the store, and undecodable names mean the file was read in the wrong encoding.
HARD_ZERO = ("contact-like value (email or phone)", "directory ID repeated in the file",
             "name with undecodable characters (wrong encoding?)")


class TrialChecksError(ValueError):
    pass


def settings(section) -> dict:
    """Validated ``checkin.trials``. Without it: min_records 100, and no anomaly of any kind tolerated."""
    section = section or {}
    if not isinstance(section, dict):
        raise TrialChecksError("checkin.trials must be a mapping")
    minimum = section.get("min_records", DEFAULT_MIN_RECORDS)
    if not isinstance(minimum, int) or isinstance(minimum, bool) or not 0 <= minimum <= 10_000_000:
        raise TrialChecksError("checkin.trials.min_records must be a whole number from 0 to 10,000,000")
    tolerances = section.get("anomaly_tolerance_pct") or {}
    if not isinstance(tolerances, dict):
        raise TrialChecksError("checkin.trials.anomaly_tolerance_pct must map anomaly kinds to percentages")
    out = {}
    for kind, pct in tolerances.items():
        if not isinstance(kind, str) or not kind:
            raise TrialChecksError("checkin.trials.anomaly_tolerance_pct: each kind is a non-empty string")
        if kind in HARD_ZERO:
            raise TrialChecksError(f"checkin.trials.anomaly_tolerance_pct: '{kind}' is never tolerated")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 <= pct <= 100:
            raise TrialChecksError(f"checkin.trials.anomaly_tolerance_pct['{kind}'] must be a percentage from 0 to 100")
        out[kind] = float(pct)
    return {"min_records": minimum, "anomaly_tolerance_pct": out}


def anomaly_kinds(anomalies: dict, records: int, tolerances: dict) -> dict:
    """{kind: {count, pct, tolerancePct, over}} for every kind counted; ``over`` when its share is above the kind's
    tolerance (0 for a kind not listed, so any count of it is over)."""
    out = {}
    for kind, count in sorted((anomalies or {}).items(), key=lambda kv: (-kv[1], kv[0])):
        if not count:
            continue
        allowed = 0.0 if kind in HARD_ZERO else float((tolerances or {}).get(kind, 0.0))
        over = count * 100.0 > allowed * records if records else True
        out[kind] = {"count": count, "pct": round(100.0 * count / records, 4) if records else None,
                     "tolerancePct": allowed, "over": over}
    return out


def judge(quality: dict, trial_settings: dict = None) -> dict:
    """The automatic checks of a measured trial: measured, enoughRecords, statusUnmapped, anomalies (every kind
    within its tolerance) and oneNumberShape; ``ready`` when all pass."""
    s = trial_settings if trial_settings is not None else settings(None)
    records = quality.get("records")
    n = records if isinstance(records, int) and not isinstance(records, bool) else 0
    kinds = anomaly_kinds(quality.get("anomalies") or {}, n, s.get("anomaly_tolerance_pct") or {})
    shape = quality.get("mainShapeShare")
    checks = {"measured": records is not None,
              "enoughRecords": n >= s.get("min_records", DEFAULT_MIN_RECORDS),
              "statusUnmapped": quality.get("statusUnmapped") == 0,
              "anomalies": not any(k["over"] for k in kinds.values()),
              "oneNumberShape": isinstance(shape, (int, float)) and not isinstance(shape, bool) and shape >= MAIN_SHAPE_PCT}
    return {"checks": checks, "anomalyKinds": kinds, "ready": all(checks.values())}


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
