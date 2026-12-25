"""A source on trial is marked invalid after failing on several separate days; the owner can re-approve it once
more, and it then gets as many days again (owner decision 2026-11-22; lc_core.validity). Days failed through our own
faults don't count, and a fix's trial_restart gives the trial fresh days (owner decision 2026-12-25)."""

import pytest

from lc_core.validity import classify, counted, entries, gate, note, restart, state, validity_name

FAIL = {"error": "TimeoutError", "message": "the catalogue didn't answer"}


def fail(v, at, threshold=3):
    return note(v, failed=True, failure=FAIL, now=at, source="xx", threshold=threshold)


def test_three_failed_days_mark_a_source_invalid_with_the_date_and_the_reason():
    v, event = fail({}, "2026-11-23T03:00:00Z")
    v, event = fail(v, "2026-11-23T03:40:00Z")  # the retry round: the same day counts once
    assert v["failedDays"] == [{"day": "2026-11-23", "class": "outside",
                                "reason": "TimeoutError: the catalogue didn't answer"}]
    assert event is None and "invalid" not in v
    v, _ = fail(v, "2026-11-24T03:00:00Z")
    v, event = fail(v, "2026-11-25T03:00:00Z")
    assert v["invalid"]["at"] == "2026-11-25T03:00:00Z"
    assert "3 separate days" in v["invalid"]["reason"] and "2026-11-23, 2026-11-24, 2026-11-25" in v["invalid"]["reason"]
    assert "TimeoutError: the catalogue didn't answer" in v["invalid"]["reason"]
    # the public log gets counts and the error's type, never the message
    assert event == {"event": "trial-invalidated", "source": "xx", "failedDays": 3, "error": "TimeoutError",
                     "class": "outside"}
    assert state(v, {"status": "approved", "at": "2026-11-22T10:00:00Z"})["state"] == "invalid"


def test_a_successful_run_clears_the_count():
    v, _ = fail({}, "2026-11-23T03:00:00Z")
    v, _ = fail(v, "2026-11-24T03:00:00Z")
    v, event = note(v, failed=False, now="2026-11-25T03:00:00Z", source="xx")
    assert v["failedDays"] == [] and v["lastSuccess"] == "2026-11-25T03:00:00Z" and event is None
    v, _ = fail(v, "2026-11-26T03:00:00Z")
    assert "invalid" not in v and state(v, None)["state"] == "failing"


def test_an_invalid_source_does_not_run_until_the_owner_re_approves_it():
    v = {}
    for day in ("23", "24", "25"):
        v, _ = fail(v, f"2026-11-{day}T03:00:00Z")
    old_approval = {"status": "approved", "by": "owner:o@x.test", "at": "2026-11-22T10:00:00Z"}
    may, kept, event = gate(v, old_approval, "xx")
    assert not may and kept == v and event["event"] == "trial-invalid"
    assert gate(v, {"status": "denied", "at": "2026-11-27T10:00:00Z"}, "xx")[0] is False

    again = {"status": "approved", "by": "owner:o@x.test", "at": "2026-11-26T08:00:00Z"}
    assert state(v, again)["state"] == "retrying"
    may, fresh, event = gate(v, again, "xx")
    assert may and event["event"] == "trial-retried" and "invalid" not in fresh and fresh["failedDays"] == []
    assert fresh["history"][0]["reason"] == v["invalid"]["reason"] and fresh["history"][0]["reapprovedAt"] == again["at"]

    # tried again for as many days, then marked invalid again with the new date and reason
    for day in ("27", "28"):
        fresh, _ = fail(fresh, f"2026-11-{day}T03:00:00Z")
    assert "invalid" not in fresh
    fresh, event = fail(fresh, "2026-11-29T03:00:00Z")
    assert fresh["invalid"]["at"] == "2026-11-29T03:00:00Z" and event["event"] == "trial-invalidated"
    shown = state(fresh, again)
    assert shown["state"] == "invalid" and shown["at"] == "2026-11-29T03:00:00Z" and len(shown["history"]) == 1


def test_times_with_offsets_compare_as_times():
    v = {"invalid": {"at": "2026-11-25T03:00:00Z", "reason": "x"}}
    assert state(v, {"status": "approved", "at": "2026-11-25T08:00:00+05:30"})["state"] == "invalid"  # 02:30 UTC
    assert state(v, {"status": "approved", "at": "2026-11-25T09:00:00+05:30"})["state"] == "retrying"  # 03:30 UTC


def test_a_new_source_is_ok_and_the_threshold_is_respected():
    assert state(None, None)["state"] == "ok"
    v, event = fail({}, "2026-11-23T03:00:00Z", threshold=1)
    assert v["invalid"] and event


def test_the_validity_path_takes_only_a_source_id():
    assert validity_name("cy-drcor") == "trials/cy-drcor/validity.json"
    with pytest.raises(ValueError):
        validity_name("../control")


def test_the_registry_sets_the_number_of_days(tmp_path):
    from lc_core.sources import invalid_after_failed_days

    assert invalid_after_failed_days() == 3  # config/sources.yaml
    path = tmp_path / "s.yaml"
    path.write_text("sources: []\n")
    assert invalid_after_failed_days(path) == 3
    path.write_text("trials: {invalid_after_failed_days: 0}\nsources: []\n")
    with pytest.raises(ValueError):
        invalid_after_failed_days(path)


# ---- owner decision 2026-12-25: issues caused by our own code must not eat into a trial's days -----------------

OURS = {"error": "KeyError", "message": "'CorNumber'"}


@pytest.mark.parametrize("failure, expected", [
    # ours: an exception of our own code, a schema mismatch, our gateway's own policy
    ({"error": "KeyError"}, "ours"),
    ({"error": "ValueError", "message": "cordata: missing columns ['CorNumber']"}, "ours"),
    ({"error": "AssertionError"}, "ours"),
    ({"error": "JSONDecodeError"}, "ours"),
    ({"error": "denied (bad-url)", "outcome": "denied", "rule": "bad-url"}, "ours"),
    ({"error": "denied (sftp-not-served)", "outcome": "denied", "rule": "sftp-not-served"}, "ours"),
    ({"error": "Denied", "rule": "sftp-path-not-allowed"}, "ours"),
    # outside: the source answered with an error or couldn't be reached
    ({"error": "FetchError", "status": 503}, "outside"),
    ({"error": "FetchError"}, "outside"),
    ({"error": "TimeoutError"}, "outside"),
    ({"error": "ConnectionResetError"}, "outside"),
    ({"error": "denied (upstream-error)", "outcome": "denied", "rule": "upstream-error"}, "outside"),
    # owner: a refusal or a missing credential
    ({"error": "FetchError", "status": 403, "refused": True}, "owner"),
    ({"error": "FetchError", "status": 451}, "owner"),
    ({"error": "denied (sftp-login-refused)", "outcome": "denied", "rule": "sftp-login-refused"}, "owner"),
    ({"error": "denied (sftp-credential-missing)", "outcome": "denied", "rule": "sftp-credential-missing"}, "owner"),
    ({"error": "denied (robots-disallowed)", "outcome": "denied", "rule": "robots-disallowed"}, "owner"),
    # unknown: only the register's catch-all matches; it counts, conservatively
    ({"error": "BadFile"}, "unknown"),
    ({"error": "held", "outcome": "held"}, "unknown"),
    ({"error": "denied (sftp-host-key-mismatch)", "outcome": "denied", "rule": "sftp-host-key-mismatch"}, "unknown"),
    ({}, "unknown"),
    # a class the caller already knows wins
    ({"error": "KeyError", "class": "outside"}, "outside"),
])
def test_each_failure_is_classed_by_the_issue_registers_rules(failure, expected):
    assert classify(failure) == expected


def test_an_unreadable_register_classes_every_failure_unknown():
    assert classify({"error": "KeyError"}, config={"rules": "not rules"}) == "unknown"


def test_days_of_ours_are_recorded_but_never_count_so_our_faults_never_mark_a_source_invalid():
    v, events = {}, []
    for day in ("23", "24", "25", "26", "27"):
        v, event = note(v, failed=True, failure=OURS, now=f"2026-12-{day}T03:00:00Z", source="xx", threshold=3)
        events.append(event)
    assert "invalid" not in v and counted(v) == []
    assert [e["class"] for e in entries(v)] == ["ours"] * 5
    assert entries(v)[0] == {"day": "2026-12-23", "class": "ours", "reason": "KeyError: 'CorNumber'"}
    # logged, with the class and the error's type only (public logs)
    assert events[0] == {"event": "trial-day-not-counted", "source": "xx", "class": "ours", "error": "KeyError",
                         "why": "a fault of ours: tracked in the issue register, never charged to the source"}
    shown = state(v, None)
    assert shown["state"] == "failing" and shown["failedDays"] == [] and len(shown["notCounted"]) == 5


def test_only_outside_owner_and_unknown_days_count_and_the_reason_names_the_days_of_ours():
    v = {}
    v, _ = note(v, failed=True, failure=FAIL, now="2026-12-21T03:00:00Z", source="xx")  # outside
    v, _ = note(v, failed=True, failure=OURS, now="2026-12-22T03:00:00Z", source="xx")  # ours: not counted
    v, _ = note(v, failed=True, failure={"error": "FetchError", "status": 403, "refused": True},
                now="2026-12-23T03:00:00Z", source="xx")  # owner
    assert "invalid" not in v and counted(v) == ["2026-12-21", "2026-12-23"]
    v, event = note(v, failed=True, failure={"error": "BadFile", "message": "an error page"},
                    now="2026-12-24T03:00:00Z", source="xx")  # unknown: counts
    assert event["event"] == "trial-invalidated" and event["failedDays"] == 3 and event["class"] == "unknown"
    assert v["invalid"]["failedDays"] == ["2026-12-21", "2026-12-23", "2026-12-24"]
    assert "1 more day(s) failed through our own faults and were not counted (2026-12-22)" in v["invalid"]["reason"]


def test_a_day_counts_if_any_of_its_failures_does():
    v, _ = note({}, failed=True, failure=OURS, now="2026-12-23T03:00:00Z", source="xx")
    v, _ = note(v, failed=True, failure=FAIL, now="2026-12-23T03:40:00Z", source="xx")  # the retry round, outside
    assert entries(v) == [{"day": "2026-12-23", "class": "outside", "reason": "TimeoutError: the catalogue didn't answer"}]
    v, _ = note(v, failed=True, failure=OURS, now="2026-12-23T04:20:00Z", source="xx")  # a later fault of ours
    assert counted(v) == ["2026-12-23"] and len(entries(v)) == 1


def test_the_old_plain_day_format_is_still_read_and_counts_as_unknown():
    old = {"failedDays": ["2026-11-23", "2026-11-24"], "lastFailure": {"at": "2026-11-24T03:00:00Z", "error": "x"}}
    assert entries(old) == [{"day": "2026-11-23", "class": "unknown", "reason": "recorded before failures were classified"},
                            {"day": "2026-11-24", "class": "unknown", "reason": "recorded before failures were classified"}]
    assert state(old, None)["failedDays"] == ["2026-11-23", "2026-11-24"]
    v, event = note(old, failed=True, failure=OURS, now="2026-11-25T03:00:00Z", source="xx")
    assert "invalid" not in v and event["event"] == "trial-day-not-counted"
    v, event = note(v, failed=True, failure=FAIL, now="2026-11-26T03:00:00Z", source="xx")
    assert event["event"] == "trial-invalidated" and v["invalid"]["failedDays"] == ["2026-11-23", "2026-11-24", "2026-11-26"]


def test_a_new_restart_marker_drops_the_days_so_far_and_the_same_marker_does_nothing():
    v = {"failedDays": ["2026-12-24", {"day": "2026-12-25", "class": "outside", "reason": "denied (upstream-error)"},
                       {"day": "2026-12-26", "class": "ours", "reason": "KeyError"}]}
    marker = {"marker": "2026-12-25 #230", "why": "Florida SFTP step trace"}
    v, event = restart(v, marker, now="2026-12-27T02:30:00Z", source="us-fl-dos")
    assert v["failedDays"] == [] and v["restart"] == {"marker": "2026-12-25 #230", "why": "Florida SFTP step trace",
                                                      "at": "2026-12-27T02:30:00Z", "dropped": 3}
    assert event == {"event": "trial-count-restarted", "source": "us-fl-dos", "marker": "2026-12-25 #230",
                     "previous": None, "failedDays": 2, "dropped": 3}
    v, _ = fail(v, "2026-12-27T03:00:00Z")
    same, event = restart(v, marker, now="2026-12-28T02:30:00Z", source="us-fl-dos")
    assert event is None and counted(same) == ["2026-12-27"]
    bumped, event = restart(same, {"marker": "2026-12-28 #241", "why": "another fix"}, now="2026-12-28T02:30:00Z",
                            source="us-fl-dos")
    assert counted(bumped) == [] and event["previous"] == "2026-12-25 #230" and event["failedDays"] == 1
    assert restart(bumped, None, now="x", source="us-fl-dos") == (bumped, None)  # no marker: nothing happens


def test_a_restart_never_lifts_an_invalid_mark_and_re_approval_keeps_the_marker():
    v = {}
    for day in ("23", "24", "25"):
        v, _ = fail(v, f"2026-11-{day}T03:00:00Z")
    marker = {"marker": "2026-11-26 #231", "why": "a fix"}
    v, _ = restart(v, marker, now="2026-11-26T02:00:00Z", source="xx")
    assert v["invalid"] and gate(v, {}, "xx")[0] is False  # only the owner lifts the mark
    may, fresh, event = gate(v, {"status": "approved", "at": "2026-11-26T08:00:00Z"}, "xx")
    assert may and event["event"] == "trial-retried" and fresh["restart"]["marker"] == "2026-11-26 #231"
    fresh, _ = fail(fresh, "2026-11-27T03:00:00Z")
    kept, event = restart(fresh, marker, now="2026-11-28T02:00:00Z", source="xx")
    assert event is None and counted(kept) == ["2026-11-27"]  # the same marker doesn't restart the new count


def test_the_registry_gives_a_sources_restart_marker(tmp_path):
    from lc_core.sources import pipelines, trial_restart

    assert trial_restart("us-fl-dos") == {"marker": "2026-12-25 #230", "why": "Florida SFTP step trace"}
    for p in pipelines():  # every marker in the registry is well formed
        trial_restart(p["id"])
    path = tmp_path / "s.yaml"
    path.write_text("sources:\n  - id: xx\n    trial_restart: {date: 2026-12-25, pr: '#9', why: a fix}\n  - id: yy\n")
    assert trial_restart("xx", path) == {"marker": "2026-12-25 #9", "why": "a fix"}
    assert trial_restart("yy", path) is None
    for bad in ("{date: 2026-12-25, pr: '9', why: a fix}", "{date: soon, pr: '#9', why: a fix}", "{date: 2026-12-25, pr: '#9'}",
                "'2026-12-25 #9'"):
        path.write_text(f"sources:\n  - id: xx\n    trial_restart: {bad}\n")
        with pytest.raises(ValueError):
            trial_restart("xx", path)
