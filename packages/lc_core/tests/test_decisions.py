import json

import pytest

from lc_core.decisions import Recorder, log_bucket_name, seal_day, seal_through, yesterday
from lc_core.events import GENESIS, verify


class PreconditionFailed(Exception):
    pass


class Listing(list):
    def __init__(self, items, prefixes):
        super().__init__(items)
        self.prefixes = prefixes


class Blob:
    def __init__(self, bucket, name):
        self.bucket, self.name = bucket, name

    def exists(self):
        return self.name in self.bucket.objects

    def _create(self, data: bytes, if_generation_match):
        if if_generation_match == 0 and self.name in self.bucket.objects:
            raise PreconditionFailed(self.name)
        if self.bucket.create_only and self.name in self.bucket.objects:
            raise PermissionError("create-only bucket")
        self.bucket.objects[self.name] = data

    def upload_from_filename(self, path, if_generation_match=None, content_type=None):
        with open(path, "rb") as f:
            self._create(f.read(), if_generation_match)

    def upload_from_string(self, data, if_generation_match=None, content_type=None):
        self._create(data.encode() if isinstance(data, str) else data, if_generation_match)

    def download_as_bytes(self):
        return self.bucket.objects[self.name]

    def download_as_text(self):
        return self.bucket.objects[self.name].decode()


class Bucket:
    """Like the decision log bucket: objects can be created, never replaced."""

    def __init__(self):
        self.objects, self.create_only = {}, True

    def blob(self, name):
        return Blob(self, name)

    def list_blobs(self, prefix="", delimiter=None):
        names = sorted(n for n in self.objects if n.startswith(prefix))
        if delimiter:
            prefixes = sorted({prefix + n[len(prefix):].split(delimiter)[0] + delimiter for n in names
                               if delimiter in n[len(prefix):]})
            return Listing([self.blob(n) for n in names if delimiter not in n[len(prefix):]], prefixes)
        return Listing([self.blob(n) for n in names], [])


def run(bucket, actor, records, run_id, tmp_path):
    seen = []
    r = Recorder(actor, log=seen.append, run_id=run_id)
    for rec in records:
        r(rec)
    return r.write(bucket, str(tmp_path)), seen


def test_a_run_writes_its_decisions_once_and_passes_every_record_on(tmp_path):
    bucket = Bucket()
    name, seen = run(bucket, "job:ingest-gb", [
        {"event": "progress", "shard": 1},
        {"event": "done", "source": "gb", "publish": "2026-11-08 part1", "changes": 12, "new_records": 2,
         "existing_changed": 10, "total": 850001, "nested": {"x": 1}},
    ], "ingest-gb-abc", tmp_path)
    assert name.startswith("runs/") and name.endswith("-job-ingest-gb-ingest-gb-abc.jsonl")
    assert [r["event"] for r in seen] == ["progress", "done", "decisions-written"]
    lines = bucket.objects[name].decode().splitlines()
    event = json.loads(lines[0])
    assert event["decision"] == "done" and event["subject"] == "gb 2026-11-08 part1" and event["run_id"] == "ingest-gb-abc"
    assert event["refs"]["changes"] == 12 and "nested" not in event["refs"]
    assert verify(lines)[0]


def test_nothing_is_written_without_decisions_and_failures_never_raise(tmp_path):
    bucket = Bucket()
    assert run(bucket, "job:x", [{"event": "progress"}], "r1", tmp_path)[0] is None
    seen = []
    r = Recorder("job:x", log=seen.append, run_id="r2")
    r({"event": "busy", "reason": "lease held"})

    class Broken:
        def blob(self, name):
            raise PermissionError("no access")

    assert r.write(Broken(), str(tmp_path)) is None
    assert seen[-1] == {"event": "decisions-unwritten", "error": "PermissionError"}


def test_days_are_sealed_in_order_into_one_verifiable_chain(tmp_path):
    bucket = Bucket()
    for day, actor, run_id in (("2026-11-07", "job:ingest-gleif", "a"), ("2026-11-08", "job:ingest-gb", "b"),
                               ("2026-11-08", "job:build-snapshot", "c")):
        r = Recorder(actor, log=lambda record: None, run_id=run_id)
        r({"event": "already-done", "source": "gleif", "publish": f"{day} full"})
        r.events[0].ts = f"{day}T02:0{run_id}0:00.000Z".replace("a0", "10").replace("b0", "20").replace("c0", "30")
        r.write(bucket, str(tmp_path))

    seals = seal_through(bucket, "2026-11-08", str(tmp_path))
    assert [s["day"] for s in seals] == ["2026-11-07", "2026-11-08"]
    first, second = seals
    assert first["previousHead"] == GENESIS and first["events"] == 1
    assert second["previousHead"] == first["head"] and second["events"] == 2
    ok, count, head = verify(bucket.objects["chains/2026-11-08.jsonl"].decode().splitlines(), start=first["head"])
    assert ok and count == 2 and head == second["head"]
    assert all("runObject" in json.loads(line)["refs"] for line in bucket.objects["chains/2026-11-08.jsonl"].decode().splitlines())

    # Sealing again changes nothing, and the next day carries on from the last head.
    assert seal_day(bucket, "2026-11-08", str(tmp_path)) == second
    assert seal_through(bucket, "2026-11-08", str(tmp_path)) == []
    empty = seal_through(bucket, "2026-11-09", str(tmp_path))[0]
    assert empty["events"] == 0 and empty["head"] == second["head"] and "chains/2026-11-09.jsonl" not in bucket.objects


def test_a_tampered_run_object_cannot_be_sealed_unnoticed(tmp_path):
    bucket = Bucket()
    name, _ = run(bucket, "job:x", [{"event": "busy", "reason": "lease held"}], "r", tmp_path)
    day = name.split("/")[1]
    sealed = seal_day(bucket, day, str(tmp_path))
    line = json.loads(bucket.objects[f"chains/{day}.jsonl"].decode())
    line["reason"] = "something else"
    assert not verify([json.dumps(line)], start=sealed["previousHead"])[0]


def test_helpers():
    assert yesterday("2026-11-01") == "2026-10-31"
    assert log_bucket_name("example-project-data") == "example-project-decision-log"
    with pytest.raises(ValueError):
        log_bucket_name("elsewhere")


# ---- single events: admin actions, deploys, merges, Terraform applies, guards ----

def test_a_single_event_becomes_a_chained_run_object_sealed_with_the_day(tmp_path):
    from lc_core.decisions import write_events

    bucket = Bucket()
    run(bucket, "job:ingest-gb", [{"event": "already-done", "source": "gb", "publish": "x"}], "r1", tmp_path)
    day = next(iter(bucket.objects))[len("runs/"):][:10]
    name = write_events(bucket, [{"ts": f"{day}T23:59:58Z", "actor": "owner:o@x.test", "action": "set-budget:1000",
                                  "subject": "monthly budget", "decision": "done", "reason": "lower\nthe cap",
                                  "trigger": "site", "component": "budget", "amount": 1000, "nested": {"x": 1}}], label="admin")
    assert name.startswith(f"runs/{day}/{day}T235958.000Z-owner-admin")
    (line,) = bucket.objects[name].decode().splitlines()
    event = json.loads(line)
    assert verify([line])[0] and event["actor"] == "owner" and "o@x.test" not in line
    assert event["reason"] == "lower the cap" and event["refs"] == {"amount": 1000, "component": "budget"}
    assert event["ts"] == f"{day}T23:59:58.000Z" and event["trigger"] == "site"
    seal = seal_day(bucket, day, str(tmp_path))
    assert seal["events"] == 2


def test_a_decision_outside_the_fixed_set_is_kept_and_nothing_overwrites(tmp_path):
    from lc_core.decisions import chain_text, public_actor, write_events

    (line,) = chain_text([{"actor": "service:budget-guard", "action": "pause", "decision": "set up", "reason": ""}]).splitlines()
    event = json.loads(line)
    assert event["decision"] == "done" and event["refs"] == {"outcome": "set up"}
    assert event["reason"] == "no reason given" and event["subject"] == "the system"
    assert public_actor("owner:a@b.c") == public_actor("owner") == "owner" and public_actor("github:system") == "github:system"
    bucket = Bucket()
    record = {"ts": "2026-11-22T01:00:00Z", "actor": "github:deploy-site", "action": "deployed", "subject": "site",
              "decision": "done", "reason": "x"}
    write_events(bucket, [record], label="42")
    with pytest.raises(PreconditionFailed):  # the same run's record twice: never replaced
        write_events(bucket, [record], label="42")
    with pytest.raises(ValueError):
        write_events(bucket, [])


def test_keeping_the_sources_parts_is_logged_with_its_outcome():
    from lc_core.decisions import _event as event_of

    def decision(name, **more):
        found = event_of("load-db", {"event": name, "date": "2027-01-08", **more})
        return found.decision, found.reason

    assert decision("parts-filled", linked=1234)[0] == decision("parts-kept", linked=1234)[0] == "done"
    assert "1,234 records" in decision("parts-filled", linked=1234)[1]
    assert decision("parts-waiting", reason="no v3") == ("skipped", "no v3")
    assert decision("parts-stale", reason="x") == decision("parts-failed", reason="x") == ("failed", "x")


def test_the_owners_actions_are_written_into_the_chain():
    from lc_core.owner import GoogleBackend

    class Storage:
        def __init__(self):
            self.buckets = {}

        def bucket(self, name):
            return self.buckets.setdefault(name, Bucket())

    backend = GoogleBackend.__new__(GoogleBackend)
    backend.project, backend._storage = "p", Storage()
    backend.record({"ts": "2026-11-22T03:04:05Z", "actor": "owner:o@x.test", "action": "pause", "subject": "control state",
                    "decision": "done", "reason": "maintenance", "trigger": "site"})
    (name,) = backend._storage.buckets["p-decision-log"].objects
    assert name.startswith("runs/2026-11-22/") and "owner-admin" in name


def test_a_recovery_run_started_by_the_check_in_is_a_decision():
    from lc_core.decisions import Recorder

    r = Recorder("job:checkin", log=lambda record: None)
    r({"event": "recovery-started", "reason": "load-db stopped the cycle", "execution": "x1", "recovery": True})
    r({"event": "checkin-report", "verdict": "failed"})
    assert [(e.action, e.subject, e.decision, e.reason) for e in r.events] == [
        ("started", "a recovery run of the daily cycle", "done", "load-db stopped the cycle")]


def test_snapshot_v3s_outcomes_are_decisions():
    from lc_core.decisions import _event as event_of

    built = event_of("build-snapshot", {"event": "v3-built", "date": "2027-01-03", "datasets": 681, "records": 97092685})
    assert (built.decision, built.subject) == ("done", "snapshot v3 2027-01-03") and "681 datasets" in built.reason
    dropped = event_of("build-snapshot", {"event": "v3-dropped", "date": "2027-01-03", "reason": "Broken"})
    waiting = event_of("build-snapshot", {"event": "v3-waiting", "date": "2027-01-03", "reason": "v2 writes its parts"})
    assert (dropped.decision, dropped.reason, waiting.decision) == ("failed", "Broken", "skipped")
