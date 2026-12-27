"""A trial's gate and a production source's anomalies in the check-in's report (owner, 2026-12-26): fix window,
at most max_anomalous_pct anomalous records, every kind traced with its reason; production measured, not applied."""

import json

from lc_core import cycle, guard, trial_checks
from lc_core.trial_checks import ANOMALOUS, REPAIRED, WITHHELD

from checkin import report
from test_checkin import GOOD_JOBS, FakeCloud, entry, go

TRIALS = {"min_records": 100, "fix_window_days": 3, "fixer_issue_pct": 1.0, "max_anomalous_pct": 30.0}
DAY = "2026-11-29"  # test_checkin's day
Q = {"records": 100_000, "statusUnmapped": 0, "mainShapeShare": 99.0, "anomalies": {}, "actions": {},
     "anomalousRecords": 0, "anomalousPct": 0.0, "withheldFields": {}, "passed": {"distinct numbers": 40},
     "fill": {"legalName": 100.0, "incorporationDate": 87.5}, "addressFill": {"postalCode": 64.2},
     "skipped": {"no name": 12}, "statusWords": [["Active", 90000], ["Dissolved", 10000]],
     "legalForms": [["Private Limited", 70000]], "numberShapes": [["99999999", 99000]], "countries": [["GB", 100000]]}
DISSOLVED = "dissolved before incorporated"


def with_kind(kind, count, action, first, q=Q, **more):
    return {**q, "anomalies": {**q["anomalies"], kind: count}, "actions": {**q["actions"], kind: {action: count}},
            "anomalyFirstSeen": {**(q.get("anomalyFirstSeen") or {}), kind: first},
            "examples": {kind: [{"directoryId": "LE1", "registrationNumber": "12", "field": "dissolutionDate",
                                 "action": action, "rule": "r", "value": "1990-01-01 (incorporated 2000-01-01)"}]}, **more}


def row(quality, settings=TRIALS, day=DAY, **trial):
    facts = {"day": day, "trials": [{"id": "x-reg", "job": "ingest-x", "quality": {"event": "quality", "quality": quality}, **trial}]}
    return report.trial_outcomes(facts, {"trials": settings})[0]


def test_a_kind_inside_its_fix_window_holds_the_trial_and_passes_after_it():
    q = with_kind(DISSOLVED, 400, WITHHELD, "2026-11-28")
    inside = row(q)
    k = inside["anomalyKinds"][DISSOLVED]
    assert k["windowDay"] == 2 and k["inWindow"] and k["action"] == WITHHELD and k["reason"] == trial_checks.REASONS[DISSOLVED]
    assert not inside["ready"] and inside["checks"]["fixWindow"] is False
    after = row(with_kind(DISSOLVED, 400, WITHHELD, "2026-11-26"))  # day 4 of 3: the fixer had its window
    assert after["anomalyKinds"][DISSOLVED]["windowDay"] == 4 and after["ready"]
    unknown = row(with_kind(DISSOLVED, 400, WITHHELD, None))  # an older report: the first day isn't known yet
    assert unknown["anomalyKinds"][DISSOLVED]["inWindow"] and not unknown["ready"]


def test_the_anomalous_share_gate_is_at_most_30_percent():
    at = row({**Q, "anomalousRecords": 30_000, "anomalousPct": 30.0})
    over = row({**Q, "anomalousRecords": 30_001, "anomalousPct": 30.001})
    assert at["checks"]["anomalous"] and at["ready"]
    assert not over["checks"]["anomalous"] and not over["ready"]
    older = row({k: v for k, v in Q.items() if k != "anomalousPct"})  # measured before this rule: not passed
    assert older["checks"]["anomalous"] is False


def test_too_few_records_never_pass_on_their_own():
    assert row({**Q, "records": 14})["checks"]["enoughRecords"] is False
    assert row({**Q, "records": 100})["checks"]["enoughRecords"] is True
    default = report.trial_outcomes({"day": DAY, "trials": [{"id": "x", "job": "j", "quality": {"quality": {**Q, "records": 99}}}]})[0]
    assert default["checks"]["enoughRecords"] is False


def test_declared_number_schemes_pass_the_one_shape_check_and_ride_on_the_row():
    # Colombia: a NIT or <chamber>-<matrícula>, by design (config/sources.yaml number_schemes)
    schemes = {"NIT": 1_711_817, "chamber-matrícula": 621_698, "(none)": 0}
    two = {**Q, "mainShapeShare": 71.0, "numberShapes": [["999999999", 1_711_817], ["99-999999", 243_402]]}
    passed = row({**two, "numberSchemes": schemes, "schemeShare": 100.0})
    assert passed["checks"]["oneNumberShape"] and passed["ready"]
    assert passed["numberSchemes"] == schemes and passed["schemeShare"] == 100.0 and passed["mainShapeShare"] == 71.0
    failed = row({**two, "numberSchemes": {**schemes, "(none)": 2_000_000}, "schemeShare": 53.8})
    assert not failed["checks"]["oneNumberShape"] and not failed["ready"]
    undeclared = row(two)
    assert not undeclared["checks"]["oneNumberShape"] and "numberSchemes" not in undeclared


def test_the_row_carries_what_the_fixer_reads_and_never_a_sample_or_a_contact_value():
    r = row(with_kind(DISSOLVED, 400, WITHHELD, "2026-11-28"))
    for k in ("fill", "addressFill", "skipped", "statusWords", "legalForms", "numberShapes", "passed", "withheldFields"):
        assert r[k] == Q[k], k
    assert r["anomalyKinds"][DISSOLVED]["examples"][0]["value"].startswith("1990-01-01")
    stored = {**Q, "sample": [{"legalName": "ACME LTD", "registrationNumber": "123", "website": "a@b.org"}]}
    facts = {"day": DAY, "trials": [{"id": "x", "job": "j", "quality": {"quality": {"records": 500, "statusUnmapped": 0}},
                                     "report": stored}]}
    r = report.trial_outcomes(facts, {"trials": TRIALS})[0]
    assert r["records"] == 500 and r["fill"] == Q["fill"] and "sample" not in r and "countries" not in r
    assert "ACME" not in json.dumps(r) and "a@b.org" not in json.dumps(r)


def test_the_needs_lines():
    q = with_kind(DISSOLVED, 400, WITHHELD, "2026-11-28")
    out, _ = go(FakeCloud(jobs=GOOD_JOBS + [entry("ingest-in-mca", {"event": "quality", "quality": q})]), settings={"trials": TRIALS})
    assert "trial in-mca measured 100,000 records; not ready: dissolved before incorporated 0.4%, fix day 2 of 3" in out["needs"]
    many = Q
    for i, kind in enumerate(("name without letters", "name shorter than 2 characters", "name holding a web address",
                              "incorporationDate in the future", "dissolutionDate before 1600")):
        many = with_kind(kind, 5 - i, ANOMALOUS if kind.startswith("name") else WITHHELD, "2026-11-29", q=many)
    many = {**many, "records": 50, "statusUnmapped": 3, "anomalousRecords": 20, "anomalousPct": 40.0}
    out, _ = go(FakeCloud(jobs=GOOD_JOBS + [entry("ingest-in-mca", {"event": "quality", "quality": many})]), settings={"trials": TRIALS})
    assert ("trial in-mca measured 50 records; not ready: enoughRecords, statusUnmapped, anomalous 40% (max 30%), "
            "name without letters 10%, fix day 1 of 3, name shorter than 2 characters 8%, fix day 1 of 3, "
            "name holding a web address 6%, fix day 1 of 3 and 2 more, "
            "likely a mapping bug (30% fixed, withheld or anomalous, over 1%)") in out["needs"]


def test_a_ready_trial_is_left_to_the_fixer():
    out, _ = go(FakeCloud(jobs=GOOD_JOBS + [entry("ingest-in-mca", {"event": "quality", "quality": Q})]), settings={"trials": TRIALS})
    assert "trial in-mca ready (100,000 records, 0% anomalous): the fixer opens the promotion PR" in out["needs"]
    (t,) = out["details"]["trials"]
    assert t["ready"] and t["fill"] == Q["fill"] and "sample" not in t


def test_production_anomalies_are_carried_measured_not_applied():
    event = {"event": "anomalies", "source": "gleif", "mode": "measure", "records": 1000, "anomalousRecords": 12,
             "anomalousPct": 1.2, "withheldFields": {"dissolutionDate": 3}, "passed": {"distinct numbers": 2},
             "newKinds": ["name without letters"],
             "kinds": {"name without letters": {"actions": {ANOMALOUS: 12}, "reason": "r", "firstSeen": DAY,
                                                "examples": [{"directoryId": "LE1", "field": "legalName", "value": "1234"}]}}}
    out, _ = go(FakeCloud(jobs=GOOD_JOBS + [entry("ingest-gleif", event)]))
    gleif = [s for s in out["details"]["sources"] if s["id"] == "gleif"][0]
    assert gleif["anomalies"]["label"] == "measured, not applied" and gleif["anomalies"]["applied"] is False
    assert gleif["anomalies"]["kinds"]["name without letters"]["examples"][0]["value"] == "1234"
    assert "GLEIF: new anomaly kind(s) name without letters (measured, not applied): for the fixer to trace" in out["issues"]
    assert "12 anomalous records measured, not applied" in out["sources"]


def test_a_production_run_held_for_anomalies_says_so():
    held = {"event": "held", "publish": "k", "anomalousPct": 41.5, "reason": "x"}
    out, _ = go(FakeCloud(jobs=GOOD_JOBS + [entry("ingest-gleif", held)]), settings={"trials": TRIALS})
    assert "GLEIF: held, 41.5% anomalous records (over 30%): the last good data is kept" in out["issues"]


def test_shares_read_plainly():
    assert [trial_checks.share(p) for p in (0.4, 0.1, 0.013, 0.0004, 12.345, 1.0, 0, None)] == [
        "0.4%", "0.1%", "0.013%", "<0.001%", "12.3%", "1%", "0%", "?%"]


def test_the_config_and_the_guard_give_the_gate_its_numbers():
    s = trial_checks.with_guard(cycle.load()["checkin"]["trials"], guard.load())
    assert s == {"min_records": 100, "fix_window_days": 3, "fixer_issue_pct": 1.0, "max_anomalous_pct": 30.0}
    assert set(trial_checks.REASONS) == set(trial_checks.KINDS)
    assert REPAIRED in trial_checks.ACTIONS
