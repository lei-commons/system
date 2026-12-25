import copy

import pytest

from lc_core import issues
from lc_core.decisions import failure
from lc_core.fetch import Denied, FetchError

RULES = issues.load()
NOW = "2026-12-24T09:00:00Z"


def source(sid="au-asic", ok=False, **outcome):
    o = {"scope": f"source:{sid}", "component": "source", "subject": sid, "label": sid.upper(), "ok": ok}
    if not ok:
        o.update({"state": "failed", "job": f"ingest-{sid}", "image": "ingest-bulk", **outcome})
    return o


def run(register, observations, day):
    return issues.update(register, observations, day, RULES, NOW)


def test_the_shipped_rules_load_and_end_with_a_catch_all():
    assert RULES["rules"][-1]["when"] == {} and RULES["rules"][-1]["class"] == "ours"
    assert {r["class"] for r in RULES["rules"]} <= set(issues.CLASSES)


@pytest.mark.parametrize("outcome, cls, hold", [
    ({"component": "source", "state": "failed", "error": "FetchError", "status": 503}, "outside", True),
    ({"component": "trial", "state": "failed", "error": "FetchError", "status": None}, "outside", True),
    ({"component": "source", "state": "failed", "error": "Denied", "rule": "upstream-error"}, "outside", True),
    ({"component": "trial", "state": "failed", "error": "TimeoutError"}, "outside", True),
    ({"component": "source", "state": "failed", "error": "FetchError", "status": 429}, "outside", True),
    ({"component": "source", "state": "failed", "error": "FetchError", "status": 403, "refused": True}, "owner", True),
    ({"component": "source", "state": "failed", "error": "ValueError"}, "ours", False),
    ({"component": "source", "state": "failed", "error": "FetchError", "status": 404}, "ours", False),
    ({"component": "trial", "state": "waiting", "waiting": "waiting-for-credential"}, "owner", False),
    ({"component": "trial", "state": "failed", "error": "Denied", "rule": "sftp-login-refused"}, "owner", False),
    ({"component": "trial", "state": "invalid"}, "owner", False),
    ({"component": "source", "state": "unavailable", "auto": True}, "outside", False),
    ({"component": "web-claims", "outcome": "model-errors", "error": "model-errors"}, "ours", False),
    ({"component": "quality", "state": "unmapped", "error": "statusUnmapped"}, "ours", False),
    ({"component": "cycle", "state": "failed", "error": "stopped"}, "ours", False),
])
def test_classes(outcome, cls, hold):
    got = issues.classify(outcome, RULES)
    assert (got["class"], got["hold"]) == (cls, hold), got
    assert "{" not in got["action"]


def test_kind_is_a_type_with_its_status_or_rule_never_a_message():
    assert issues.kind({"error": "FetchError", "status": 503}) == "FetchError-503"
    assert issues.kind({"error": "Denied", "rule": "upstream-error"}) == "Denied-upstream-error"
    assert issues.kind({"waiting": "waiting-for-credential"}) == "waiting-for-credential"
    assert issues.kind({"error": "weird error: with/stuff"}) == "weird-error-with-stuff"


def test_an_outage_opens_an_issue_holds_the_source_and_lifts_by_itself():
    reg, events, alerts = run({}, [source(error="FetchError", status=503)], "2026-12-24")
    issue = reg["issues"]["source:au-asic:FetchError-503"]
    assert issue["class"] == "outside" and issue["state"] == "auto-handling" and issue["daysSeen"] == 1
    assert reg["holds"]["au-asic"] == {"since": "2026-12-24", "key": issue["key"], "job": "ingest-au-asic", "why": issue["action"]}
    assert [e["event"] for e in events] == ["issue-opened", "source-held"] and alerts == []
    # next day: the job's one try finds it still down
    reg, events, _ = run(reg, [source(state="unavailable", auto=True, error=None)], "2026-12-25")
    assert list(reg["issues"]) == ["source:au-asic:FetchError-503"] and reg["issues"]["source:au-asic:FetchError-503"]["daysSeen"] == 2
    assert events == [] and reg["issues"]["source:au-asic:FetchError-503"]["held"] == "2026-12-24"
    # the day after, it answers
    reg, events, _ = run(reg, [source(ok=True)], "2026-12-26")
    assert reg["issues"]["source:au-asic:FetchError-503"]["state"] == "closed" and reg["holds"] == {}
    assert [e["event"] for e in events] == ["issue-closed", "hold-lifted"]


def test_the_same_day_twice_changes_nothing_more():
    reg, _, _ = run({}, [source(error="ValueError")], "2026-12-24")
    again = copy.deepcopy(reg)
    reg, events, alerts = run(again, [source(error="ValueError")], "2026-12-24")
    assert reg["issues"]["source:au-asic:ValueError"]["daysSeen"] == 1 and events == [] and alerts == []


def test_ours_is_alerted_once_when_it_lasts_and_owner_the_day_it_opens():
    reg, _, alerts = run({}, [source(error="ValueError")], "2026-12-24")
    assert alerts == []
    reg, _, alerts = run(reg, [source(error="ValueError")], "2026-12-25")
    assert [a["key"] for a in alerts] == ["source:au-asic:ValueError"]
    reg, _, alerts = run(reg, [source(error="ValueError")], "2026-12-26")
    assert alerts == []
    trial = {"scope": "trial:us-fl-dos", "component": "trial", "subject": "us-fl-dos", "ok": False, "state": "waiting",
             "waiting": "waiting-for-credential"}
    reg, _, alerts = run(reg, [trial], "2026-12-26")
    assert [a["class"] for a in alerts] == ["owner"]


def test_a_new_kind_of_failure_replaces_the_old_issue_of_that_part():
    reg, _, _ = run({}, [source(error="ValueError")], "2026-12-24")
    reg, events, _ = run(reg, [source(error="KeyError")], "2026-12-25")
    assert reg["issues"]["source:au-asic:ValueError"]["closedWhy"] == "now KeyError"
    assert reg["issues"]["source:au-asic:KeyError"]["state"] == "open"


def test_holds_only_for_jobs_that_honour_them_and_only_after_every_try():
    reg, _, _ = run({}, [source("gb-coh", error="FetchError", status=503, image=None)], "2026-12-24")
    assert reg["holds"] == {} and reg["issues"]["source:gb-coh:FetchError-503"]["class"] == "outside"


def test_a_long_hold_becomes_the_owners():
    reg, _, _ = run({}, [source(error="FetchError", status=503)], "2026-12-24")
    for d in range(25, 32):  # 2026-12-31: seven days held
        reg, events, alerts = run(reg, [source(state="unavailable", auto=True, error=None)], f"2026-12-{d}")
    issue = reg["issues"]["source:au-asic:FetchError-503"]
    assert issue["class"] == "owner" and issue["state"] == "waiting-on-owner" and "held for 7 days" in issue["action"]
    assert [e["event"] for e in events] == ["issue-escalated"] and [a["class"] for a in alerts] == ["owner"]


def test_parts_no_longer_observed_close_and_old_closed_issues_go():
    reg, _, _ = run({}, [source(error="ValueError")], "2026-12-01")
    reg, events, _ = run(reg, [], "2026-12-08")
    assert reg["issues"]["source:au-asic:ValueError"]["closedWhy"] == "not seen since 2026-12-01"
    reg, _, _ = run(reg, [], "2027-01-08")
    assert reg["issues"] == {}


def test_counts_and_order():
    reg, _, _ = run({}, [source("a", error="ValueError"), source("b", error="FetchError", status=403, refused=True)], "2026-12-24")
    assert issues.counts(reg) == {"open": 2, "ours": 1, "owner": 1}
    assert [i["subject"] for i in issues.open_issues(reg)] == ["b", "a"]


def test_the_jobs_read_their_hold_and_never_fail_on_a_bad_register():
    env = {"LC_CONTROL_STATE_URI": "gs://bucket-control/state.json"}
    assert issues.register_uri(env) == "gs://bucket-control/issues.json"
    seen = []
    hold = issues.hold_for("au-asic", env, read=lambda uri: seen.append(uri) or {"holds": {"au-asic": {"since": "2026-12-24"}}})
    assert hold == {"since": "2026-12-24"} and seen == ["gs://bucket-control/issues.json"]
    assert issues.hold_for("ie-cro", env, read=lambda uri: {"holds": {}}) is None

    def broken(uri):
        raise OSError("no")
    assert issues.hold_for("au-asic", env, read=broken) is None
    assert issues.hold_for("au-asic", {}, read=broken) is None


def test_which_failures_keep_a_source_held():
    assert issues.holds_on(failure(FetchError("https://x/y answered 503", status=503)), "source", RULES)
    assert issues.holds_on({"error": "Denied", "rule": "upstream-error"}, "trial", RULES)
    assert not issues.holds_on(failure(ValueError("bad")), "source", RULES)
    assert not issues.holds_on({"error": "Denied", "rule": "sftp-login-refused"}, "trial", RULES)


def test_a_failure_carries_the_sources_status_and_the_gateways_rule():
    assert failure(FetchError("down", status=503)) == {"event": "failed", "error": "FetchError", "message": "down", "status": 503}
    assert failure(FetchError("no", status=403))["refused"] is True
    assert failure(Denied(502, "upstream-error", "TimeoutError"))["rule"] == "upstream-error"
    assert "status" not in failure(ValueError("x"))


def test_evidence_names_are_stable():
    assert issues.evidence_name("source:au-asic:FetchError-503", "2026-12-24") == "issues/source:au-asic:FetchError-503/2026-12-24.json"


def test_a_bad_config_is_refused(tmp_path):
    p = tmp_path / "issues.yaml"
    p.write_text("rules: [{when: {component: source}, class: ours, action: x}]\n")
    with pytest.raises(issues.IssuesConfigError):
        issues.load(p)
    p.write_text("rules: [{when: {colour: red}, class: ours, action: x}, {when: {}, class: ours, action: y}]\n"
                 "holds: {escalate_after_days: 7}\nalert: {ours_after_days: 2}\nclosed_kept_days: 3\nstale_after_days: 7\n")
    with pytest.raises(issues.IssuesConfigError):
        issues.load(p)
