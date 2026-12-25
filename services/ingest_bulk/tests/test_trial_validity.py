"""A trial job stops once its source is marked invalid, counts its failed days, and starts over once the owner
re-approves it (lc_core.validity; owner decision 2026-11-22). Days failed through our own faults don't count, and a
fix's trial_restart drops the days so far (owner decision 2026-12-25)."""

from ingest_bulk.job import trial_gate, trial_outcome


class Store:
    def __init__(self, validity=None):
        self.files = {"validity.json": validity} if validity is not None else {}

    def read_json(self, name):
        return self.files.get(name)

    def write_json(self, name, data):
        self.files[name] = data


def outcome(store, result, ended=None, at="2026-11-23T03:00:00Z", log=None):
    trial_outcome("xx", store, result, ended or {}, log=(log.append if log is not None else lambda e: None), now=at, threshold=3)


def test_denied_runs_on_three_days_mark_the_source_invalid_and_its_job_then_stops():
    store, events = Store(), []
    for day in ("23", "24", "25"):
        outcome(store, "denied", {"rule": "upstream-error", "reason": "TimeoutError at the catalogue"},
                at=f"2026-11-{day}T03:00:00Z", log=events)
    mark = store.files["validity.json"]["invalid"]
    assert mark["at"] == "2026-11-25T03:00:00Z" and "denied (upstream-error): TimeoutError at the catalogue" in mark["reason"]
    assert events[-1]["event"] == "trial-invalidated"

    events.clear()
    approval = {"xx": {"status": "approved", "at": "2026-11-22T10:00:00Z"}}
    assert trial_gate("xx", store, decisions=approval, log=events.append) is False
    assert events == [{"event": "trial-invalid", "source": "xx", "since": "2026-11-25T03:00:00Z",
                       "why": "marked invalid; it runs again only once the owner re-approves it"}]
    assert store.files["validity.json"]["invalid"] == mark  # written back, so the lifecycle rule keeps it


def test_a_re_approved_source_runs_again_with_a_fresh_count():
    store = Store({"failedDays": ["2026-11-23", "2026-11-24", "2026-11-25"],
                   "invalid": {"at": "2026-11-25T03:00:00Z", "reason": "r"}})
    events = []
    assert trial_gate("xx", store, decisions={"xx": {"status": "approved", "at": "2026-11-26T09:00:00Z"}}, log=events.append)
    assert events[0]["event"] == "trial-retried" and store.files["validity.json"]["failedDays"] == []


def test_paused_busy_and_halted_runs_count_nothing_and_a_measured_run_clears_the_count():
    store = Store()
    outcome(store, "denied", {"rule": "system-not-running"})
    outcome(store, "halted")
    outcome(store, "busy")
    assert store.files == {}
    outcome(store, "held", {"reason": "volume guard"})
    assert [(d["day"], d["class"]) for d in store.files["validity.json"]["failedDays"]] == [("2026-11-23", "unknown")]
    outcome(store, "already-done", at="2026-11-24T03:00:00Z")
    assert store.files["validity.json"]["failedDays"] == []


def test_a_source_never_marked_runs():
    store = Store()
    assert trial_gate("xx", store, decisions={}) is True


def test_a_trial_failing_only_through_our_own_faults_is_never_marked_invalid():
    store, events = Store(), []
    for day in ("23", "24", "25", "26"):
        outcome(store, "denied", {"rule": "bad-url", "reason": "not a URL the gateway takes"}, at=f"2026-12-{day}T03:00:00Z",
                log=events)
    validity = store.files["validity.json"]
    assert "invalid" not in validity and {d["class"] for d in validity["failedDays"]} == {"ours"}
    assert [e["event"] for e in events] == ["trial-day-not-counted"] * 4
    assert trial_gate("xx", store, decisions={}, restart=False) is True


def test_an_exception_of_ours_does_not_count_but_the_sources_own_errors_do():
    from ingest_bulk.job import trial_note

    store, events = Store(), []
    trial_note("xx", store, failed=True, failure={"error": "KeyError", "message": "'CorNumber'"}, now="2026-12-23T03:00:00Z",
               threshold=2, log=events.append)
    trial_note("xx", store, failed=True, failure={"error": "FetchError", "status": 503, "message": "503"},
               now="2026-12-24T03:00:00Z", threshold=2, log=events.append)
    assert "invalid" not in store.files["validity.json"]
    trial_note("xx", store, failed=True, failure={"error": "FetchError", "status": 503, "message": "503"},
               now="2026-12-25T03:00:00Z", threshold=2, log=events.append)
    assert store.files["validity.json"]["invalid"]["failedDays"] == ["2026-12-24", "2026-12-25"]
    assert events[-1]["event"] == "trial-invalidated"


def test_a_fix_with_a_new_restart_marker_gives_the_trial_fresh_days():
    store = Store({"failedDays": ["2026-12-24", "2026-12-25"]})  # two days in the old format (Florida's)
    events = []
    marker = {"marker": "2026-12-25 #230", "why": "Florida SFTP step trace"}
    assert trial_gate("us-fl-dos", store, decisions={}, log=events.append, restart=marker, now="2026-12-26T02:30:00Z")
    assert events == [{"event": "trial-count-restarted", "source": "us-fl-dos", "marker": "2026-12-25 #230",
                       "previous": None, "failedDays": 2, "dropped": 2}]
    assert store.files["validity.json"]["failedDays"] == []
    events.clear()
    assert trial_gate("us-fl-dos", store, decisions={}, log=events.append, restart=marker)
    assert events == []  # the same marker: nothing more


def test_the_trial_gate_reads_the_restart_marker_from_the_registry():
    store, events = Store({"failedDays": ["2026-12-24"]}), []
    assert trial_gate("us-fl-dos", store, decisions={}, log=events.append)
    assert events[0]["event"] == "trial-count-restarted" and events[0]["marker"] == "2026-12-25 #230"
