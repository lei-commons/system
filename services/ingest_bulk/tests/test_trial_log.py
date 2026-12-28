"""Every trial run's start and end are in the decision log (owner, 2026-12-28)."""

import json
import sys
import types
from contextlib import nullcontext

import pytest
from lc_core.decisions import Recorder, _event
from lc_core.fetch import FetchError

from ingest_bulk import job


class Blob:
    def __init__(self, bucket, name):
        self.bucket, self.name = bucket, name

    def upload_from_string(self, text, **kw):
        assert kw["if_generation_match"] == 0
        self.bucket.objects[self.name] = text

    def upload_from_filename(self, path, **kw):
        with open(path) as f:
            self.upload_from_string(f.read(), **kw)


class Bucket:
    def __init__(self):
        self.objects = {}

    def blob(self, name):
        return Blob(self, name)


@pytest.fixture
def trial(monkeypatch):
    """main() for a source on trial, with everything outside it faked; ``result`` is what its run does."""
    buckets, state = {}, {"stage": "trial", "hold": None}

    class Client:
        def bucket(self, name):
            return buckets.setdefault(name, Bucket())

    storage = types.ModuleType("google.cloud.storage")
    storage.Client = Client
    cloud = types.ModuleType("google.cloud")
    cloud.storage = storage
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.storage", storage)
    for name, value in {"LC_DATA_BUCKET": "x-data", "LC_SOURCE": "ro-onrc", "LC_GATEWAY_URL": "https://gateway.invalid",
                        "LC_FIELDS_CONFIG": "unused", "CLOUD_RUN_EXECUTION": "ingest-ro-abc12"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("lc_core.sources.stage", lambda source: state["stage"])
    monkeypatch.setattr("lc_core.sources.unavailable", lambda source, day: None)
    monkeypatch.setattr("lc_core.issues.hold_for", lambda source: state["hold"])
    monkeypatch.setattr("lc_ingest.trials.remove", lambda *a: 0)
    monkeypatch.setattr("lc_ingest.trials.refresh", lambda *a: 2)
    monkeypatch.setattr(job, "Gateway", lambda *a: None)
    monkeypatch.setattr(job.AllowList, "load", lambda path: None)
    monkeypatch.setattr(job, "GcsStore", lambda *a: None)
    monkeypatch.setattr(job, "lease", lambda *a: nullcontext())
    for name in ("note_login", "trial_outcome", "trial_note"):
        monkeypatch.setattr(job, name, lambda *a, **k: None)
    monkeypatch.setattr(job, "trial_gate", lambda *a, **k: True)
    monkeypatch.setattr(job.health, "note", lambda *a, **k: None)

    def main(result, **settings):
        state.update(settings)
        monkeypatch.setattr(job, "run", lambda *a, log, **k: result(log))
        try:
            code = job.main()
        except Exception as exc:
            code = type(exc).__name__
        objects = buckets["x-decision-log"].objects if "x-decision-log" in buckets else {}
        events = [json.loads(line) for name in objects for line in objects[name].splitlines()]
        return code, objects, [e for e in events if "the trial of" in e["action"]]
    return main


def measured(log):
    log({"event": "measured", "source": "ro-onrc", "publish": "2026-12", "records": 415000})
    return "done"


def test_a_measuring_run_logs_its_start_at_once_and_its_records_at_the_end(trial):
    code, objects, events = trial(measured)
    assert code == 0 and [e["action"] for e in events] == ["started the trial of", "finished the trial of"]
    start = next(name for name in objects if "trial-started" in name)
    assert len(objects[start].splitlines()) == 1 and len(objects) == 2  # the start is an object of its own
    assert events[0]["run_id"] == "ingest-ro-abc12" and events[0]["ts"] <= events[1]["ts"]
    assert events[1]["decision"] == "done" and events[1]["reason"] == "415,000 records measured in 0 s"


def test_a_failure_is_logged_once_with_its_reason(trial):
    def timeout(log):
        raise FetchError("the host timed out", status=504)

    code, _, events = trial(timeout)
    assert code == "FetchError" and [e["decision"] for e in events] == ["done", "failed"]
    assert events[1]["reason"] == "failed after 0 s: FetchError: the host timed out"


def test_a_gateway_refusal_is_logged_with_its_reason(trial):
    def refused(log):
        log({"event": "denied", "source": "ro-onrc", "reason": "TimeoutError", "rule": "upstream-error"})
        return "denied"

    code, _, events = trial(refused)
    assert code == 1 and events[-1]["decision"] == "failed" and events[-1]["reason"].endswith(": TimeoutError")


def test_an_unchanged_day_and_a_held_source_are_not_failures(trial):
    code, objects, events = trial(lambda log: "already-done")
    assert code == 0 and (events[-1]["decision"], events[-1]["reason"]) == ("skipped", "nothing new to measure; took 0 s")
    objects.clear()

    def down(log):
        raise FetchError("down", status=503)

    code, _, events = trial(down, hold={"since": "2026-12-24"})
    assert code == 0 and events[-1]["decision"] == "skipped" and events[-1]["reason"].startswith("still down after")


def test_a_production_run_logs_no_trial(trial):
    assert trial(measured, stage="production")[2] == []


def test_a_log_that_cant_be_written_never_stops_the_trial():
    class Broken:
        def blob(self, name):
            raise OSError("no")

    seen = []
    assert Recorder("job:ingest-ro", seen.append).now({"event": "trial-started", "source": "ro-onrc"}, Broken(), "x") is None
    assert seen[-1] == {"event": "decisions-unwritten", "error": "OSError"}


@pytest.mark.parametrize("seconds,words", [(45, "45 s"), (59.7, "1 min"), (732, "12 min"), (3599, "1 h 0 min"), (5580, "1 h 33 min")])
def test_how_long_it_took_in_words(seconds, words):
    event = _event("job:x", {"event": "trial-finished", "source": "x", "outcome": "done", "records": 1, "seconds": seconds})
    assert event.reason == f"1 records measured in {words}"
