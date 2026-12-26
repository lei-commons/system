"""A trial's anomalies judged per kind against config/cycle.yaml checkin.trials (owner, 2026-12-26), and the counts
the daily fixer reads from the check-in's report."""

import json

import pytest
from lc_core import cycle, trial_checks

from checkin import report
from test_checkin import GOOD_JOBS, FakeCloud, entry, go

TRIALS = {"min_records": 100, "anomaly_tolerance_pct": {
    "same name, country and postcode as an earlier record": 1.0, "dissolved before incorporated": 0.1,
    "name shorter than 2 characters": 0.01, "name without letters": 0.01, "incorporationDate in the future": 0.1}}
Q = {"records": 100_000, "statusUnmapped": 0, "mainShapeShare": 99.0, "anomalies": {},
     "fill": {"legalName": 100.0, "incorporationDate": 87.5}, "addressFill": {"postalCode": 64.2},
     "skipped": {"no name": 12}, "statusWords": [["Active", 90000], ["Dissolved", 10000]],
     "legalForms": [["Private Limited", 70000]], "numberShapes": [["99999999", 99000]], "countries": [["GB", 100000]]}


def row(quality, settings=TRIALS, **trial):
    facts = {"trials": [{"id": "x-reg", "job": "ingest-x", "quality": {"event": "quality", "quality": quality}, **trial}]}
    return report.trial_outcomes(facts, {"trials": settings})[0]


def test_each_kind_is_judged_against_its_own_tolerance():
    within = row({**Q, "anomalies": {"same name, country and postcode as an earlier record": 900,  # 0.9% of 1%
                                     "dissolved before incorporated": 100}})                          # 0.1% of 0.1%
    assert within["ready"] and within["checks"]["anomalies"]
    assert within["anomalies"] == 1000  # the total stays, for older readers
    assert within["anomalyKinds"]["dissolved before incorporated"] == {"count": 100, "pct": 0.1, "tolerancePct": 0.1,
                                                                       "over": False}
    over = row({**Q, "anomalies": {"dissolved before incorporated": 400, "same name, country and postcode as an earlier record": 900}})
    assert not over["ready"] and not over["checks"]["anomalies"]
    assert over["anomalyKinds"]["dissolved before incorporated"]["over"] is True
    assert over["anomalyKinds"]["same name, country and postcode as an earlier record"]["over"] is False


def test_unlisted_and_hard_zero_kinds_allow_none():
    for kind in ("contact-like value (email or phone)", "directory ID repeated in the file",
                 "name with undecodable characters (wrong encoding?)", "name holding a web address"):
        r = row({**Q, "anomalies": {kind: 1}})
        assert r["anomalyKinds"][kind]["tolerancePct"] == 0.0 and r["anomalyKinds"][kind]["over"] is True, kind
        assert not r["ready"]
    # a hard-zero kind can't be given a tolerance, in code or in config
    assert trial_checks.anomaly_kinds({"contact-like value (email or phone)": 1}, 10**6,
                                      {"contact-like value (email or phone)": 5.0})["contact-like value (email or phone)"]["over"]
    with pytest.raises(trial_checks.TrialChecksError):
        trial_checks.settings({"anomaly_tolerance_pct": {"directory ID repeated in the file": 0.1}})
    with pytest.raises(cycle.CycleConfigError):
        cycle.checkin({"enabled": True, "watchdog_utc": "08:17", "final_after_minutes": 120, "github": [],
                       "recovery": {"enabled": True, "max_runs_per_day": 1, "wait_minutes": 15, "latest_start_utc": "16:00"},
                       "trials": {"anomaly_tolerance_pct": {"contact-like value (email or phone)": 1}}})


def test_too_few_records_never_pass_on_their_own():
    small = row({**Q, "records": 14})
    assert small["checks"]["enoughRecords"] is False and not small["ready"]
    assert row({**Q, "records": 100})["checks"]["enoughRecords"] is True
    # with no settings at all: at least 100 records and no anomaly of any kind
    default = report.trial_outcomes({"trials": [{"id": "x", "job": "j", "quality": {"quality": {**Q, "records": 99}}}]})[0]
    assert default["checks"]["enoughRecords"] is False
    strict = report.trial_outcomes({"trials": [{"id": "x", "job": "j", "quality": {"quality": {
        **Q, "anomalies": {"same name, country and postcode as an earlier record": 1}}}}]}, {})[0]
    assert strict["checks"]["anomalies"] is False and strict["checks"]["enoughRecords"] is True


def test_the_row_carries_the_counts_the_fixer_reads_and_never_a_sample():
    r = row(Q)
    for k in ("fill", "addressFill", "skipped", "statusWords", "legalForms", "numberShapes"):
        assert r[k] == Q[k], k
    # the bucket's report fills in what the event lacks; its sample never comes through
    stored = {**Q, "sample": [{"legalName": "ACME LTD", "registrationNumber": "123"}]}
    facts = {"trials": [{"id": "x", "job": "j", "quality": {"quality": {"records": 500, "statusUnmapped": 0}},
                         "report": stored}]}
    r = report.trial_outcomes(facts, {"trials": TRIALS})[0]
    assert r["records"] == 500 and r["fill"] == Q["fill"] and "sample" not in r and "countries" not in r
    assert "ACME" not in json.dumps(r)


def test_the_needs_line_names_each_kind_over_its_tolerance():
    q = {**Q, "anomalies": {"dissolved before incorporated": 400}}
    out, _ = go(FakeCloud(jobs=GOOD_JOBS + [entry("ingest-in-mca", {"event": "quality", "quality": q})]),
                settings={"trials": TRIALS})
    assert ("trial in-mca measured 100,000 records; not ready: anomalies: dissolved before incorporated 0.4% "
            "(allowed 0.1%)") in out["needs"]
    many = {**Q, "statusUnmapped": 3, "records": 50, "anomalies": {
        "name without letters": 5, "name shorter than 2 characters": 4, "name holding a web address": 3,
        "incorporationDate in the future": 2, "dissolutionDate before 1600": 1}}
    out, _ = go(FakeCloud(jobs=GOOD_JOBS + [entry("ingest-in-mca", {"event": "quality", "quality": many})]),
                settings={"trials": TRIALS})
    assert ("not ready: enoughRecords, statusUnmapped, anomalies: name without letters 10% (allowed 0.01%), "
            "name shorter than 2 characters 8% (allowed 0.01%), name holding a web address 6% (allowed 0%) and 2 more") in out["needs"]


def test_a_ready_trial_is_left_to_the_fixer():
    out, seen = go(FakeCloud(jobs=GOOD_JOBS + [entry("ingest-in-mca", {"event": "quality", "quality": Q})]),
                   settings={"trials": TRIALS})
    assert ("trial in-mca passes the automatic checks (100,000 records): the fixer reviews its fill rates, vocabulary "
            "and skips and opens the promotion PR") in out["needs"]
    (t,) = out["details"]["trials"]
    assert t["ready"] and t["fill"] == Q["fill"] and "sample" not in t


def test_shares_read_plainly():
    assert [trial_checks.share(p) for p in (0.4, 0.1, 0.013, 0.0004, 12.345, 1.0, 0, None)] == [
        "0.4%", "0.1%", "0.013%", "<0.001%", "12.3%", "1%", "0%", "?%"]


def test_every_configured_kind_is_one_quality_can_count():
    """A renamed kind in lc_ingest.quality would otherwise silently stop matching its tolerance."""
    from lc_ingest.quality import KINDS

    configured = cycle.load()["checkin"]["trials"]["anomaly_tolerance_pct"]
    assert configured and set(configured) <= set(KINDS), set(configured) - set(KINDS)
    assert set(trial_checks.HARD_ZERO) <= set(KINDS)
    assert cycle.load()["checkin"]["trials"]["min_records"] == 100
