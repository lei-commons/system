"""The anomaly impact replay (lc_ingest.impact): enforce mode's screen over the stored production records, reported
apart, with nothing written to any store."""

import gzip
import json
from datetime import date

import pytest
from lc_core.decisions import _event
from lc_core.guard import GuardSettings
from lc_core.sources import pipelines
from lc_core.trial_checks import ANOMALOUS, CONTACT, EXAMPLE_CHARS, REASONS, REPAIRED, REQUIRED, WITHHELD
from lc_ingest import impact, repair
from lc_ingest.store import FORMAT, encode_records, shard_of

TODAY = date(2026, 12, 26)
GUARD = GuardSettings(0.1, 0, (), 30.0, "measure")
STREET = "1 High Street"


class WriteAttempted(AssertionError):
    pass


class Blob:
    def __init__(self, bucket, name):
        self.bucket, self.name = bucket, name

    def exists(self):
        return self.name in self.bucket.objects

    def download_as_bytes(self):
        self.bucket.reads.append(self.name)
        return self.bucket.objects[self.name]

    def __getattr__(self, attr):  # upload_from_string, upload_from_filename, delete, rewrite, compose ...
        raise WriteAttempted(f"the replay tried {attr} on {self.name}")


class ReadOnlyBucket:
    """A data bucket whose every write fails the test."""

    def __init__(self):
        self.objects, self.reads = {}, []

    def blob(self, name):
        return Blob(self, name)

    def __getattr__(self, attr):  # delete_blob, copy_blob, list_blobs ...
        raise WriteAttempted(f"the replay tried bucket.{attr}")


def put_store(bucket, prefix, records, manifest=True, shards=True):
    by_shard = {}
    for r in records:
        by_shard.setdefault(shard_of(r["directoryId"]), {})[r["directoryId"]] = r
    if manifest:
        bucket.objects[f"{prefix}/manifest.json"] = json.dumps({"format": FORMAT, "records": len(records),
                                                                "processed": []}).encode()
    if shards:
        for n, recs in by_shard.items():
            bucket.objects[f"{prefix}/records/{n:03d}.jsonl.gz"] = encode_records(recs)


class FakeReports:
    def __init__(self):
        self.files = {}

    def write_json(self, name, data):
        self.files[name] = json.loads(json.dumps(data))

    def read_json(self, name):
        return self.files.get(name)

    def create_once(self, name, data):
        if name in self.files:
            return False
        self.files[name] = data
        return True


def rec(directory_id, **extra):
    base = {"directoryId": directory_id, "legalName": f"COMPANY {directory_id}", "registrationNumber": directory_id,
            "legalJurisdiction": "GB", "legalAddress": {"country": "GB", "postalCode": "AB1", "addressLines": [STREET]}}
    return {**base, **extra}


def same_shard_ids(count, prefix="S"):
    """``count`` directory IDs that live in one shard (the same-name rule works within a shard)."""
    by_shard = {}
    for i in range(10_000):
        ids = by_shard.setdefault(shard_of(f"{prefix}{i}"), [])
        ids.append(f"{prefix}{i}")
        if len(ids) == count:
            return ids
    raise AssertionError("no shard found")


def registry(*stores, trial=()):
    out = [{"id": s, "label": s.upper(), "store": f"{s}-store", "stage": "production", "relationships": None}
           for s in stores]
    return out + [{"id": t, "label": t, "store": f"{t}-store", "stage": "trial", "relationships": None} for t in trial]


def hand_case():
    """Source a: 5 stored records and a tombstone; source b: 2 records, one without a jurisdiction or country."""
    bucket = ReadOnlyBucket()
    twin1, twin2 = same_shard_ids(2)
    put_store(bucket, "a-store", [
        rec("A1"),                                                              # untouched
        rec("A2", incorporationDate="2001-02-03T00:00:00Z"),                    # date repaired: published, changed
        rec("A3", incorporationDate="2999-01-01"),                              # date withheld: published, changed
        rec("A4", legalName="1234"),                                            # name without letters: anomalous
        rec(twin1, legalName="TWIN LTD"), rec(twin2, legalName="TWIN LTD"),     # distinct numbers: both passed
        {"directoryId": "OLD", "legalName": "OLD CO", "labels": ["merged:A1"]},  # tombstone: counted apart
    ])
    put_store(bucket, "b-store", [
        rec("B1"),
        {**rec("B2"), "legalJurisdiction": None, "legalAddress": {"addressLines": [STREET]}},  # required: anomalous
    ])
    return bucket


def test_the_replay_never_writes_to_a_store_and_matches_a_hand_computed_case():
    bucket, reports, events = hand_case(), FakeReports(), []
    out = impact.run(data_bucket=bucket, reports=reports, registry=registry("a", "b", trial=("t",)), guard=GUARD,
                     today=TODAY, task=0, tasks=1, execution="exec-1", log=events.append)
    assert out == {"sources": ["a", "b"], "summary": True}
    assert all(name.startswith(("a-store/", "b-store/")) for name in bucket.reads)  # never the trial's prefix
    a, b = reports.files["sources/a.json"], reports.files["sources/b.json"]
    assert (a["records"], a["tombstones"], a["anomalousRecords"], a["publishedWithFieldsChanged"]) == (6, 1, 1, 2)
    assert a["anomalousPct"] == round(100 / 6, 3) and a["wouldHold"] is False
    assert a["kinds"]["name without letters"]["actions"] == {ANOMALOUS: 1}
    assert a["kinds"]["incorporationDate not a date"]["actions"] == {REPAIRED: 1}
    assert a["kinds"]["incorporationDate in the future"]["actions"] == {WITHHELD: 1}
    assert a["fields"] == {"incorporationDate": {REPAIRED: 1, WITHHELD: 1}}
    assert a["withheldFields"] == {"incorporationDate": 1} and a["passed"] == {"distinct numbers": 1}
    assert (b["records"], b["anomalousRecords"], b["anomalousPct"], b["wouldHold"]) == (2, 1, 50.0, True)
    assert b["kinds"][REQUIRED]["actions"] == {ANOMALOUS: 1}
    total = reports.files["summary.json"]["total"]
    assert (total["records"], total["anomalousRecords"], total["tombstones"], total["publishedWithFieldsChanged"]) == (8, 2, 1, 2)
    assert total["anomalousPct"] == 25.0 and total["wouldHold"] == ["b"] and total["sources"] == 2
    assert total["kinds"][REQUIRED] == {"actions": {ANOMALOUS: 1}, "reason": REASONS[REQUIRED], "sources": 1}
    assert reports.files["summary.json"]["skipped"] == [{"source": "t", "store": "t-store", "why": "on trial: no production store"}]
    assert [e["event"] for e in events] == ["impact", "impact", "impact-done"]
    assert events[0] == {"event": "impact", "source": "a", "records": 6, "tombstones": 1, "anomalousRecords": 1,
                         "anomalousPct": a["anomalousPct"], "publishedWithFieldsChanged": 2, "wouldHold": False,
                         "kinds": {"incorporationDate in the future": 1, "incorporationDate not a date": 1,
                                   "name without letters": 1},
                         "withheldFields": {"incorporationDate": 1}}


def test_the_enforce_logic_is_repairs_own_screen():
    """The replay imports the runner's screen; it has no rules of its own. Its counts equal the screen's own over the
    same records, shard by shard, as the runner's diff step runs it in enforce mode."""
    assert impact.Screen is repair.Screen
    assert not any(hasattr(impact, name) for name in ("name_kinds", "contact_like", "usable_name"))
    bucket = hand_case()
    reader = impact.StoreReader(bucket, "a-store")
    direct = repair.Screen(TODAY, scope="shard")
    for n in range(256):
        direct.new_shard()
        for r in reader.records(n):
            if not r.get("labels"):
                direct.record(direct.fields(r))
    got = impact.replay(reader, TODAY, GUARD)
    s = direct.summary()
    assert (got["records"], got["anomalousRecords"], got["passed"]) == (s["checked"], s["anomalousRecords"], s["passed"])
    assert {k: v["actions"] for k, v in got["kinds"].items()} == s["actions"]


def test_examples_follow_the_value_rules():
    bucket, reports = ReadOnlyBucket(), FakeReports()
    long_date = "x" * 200
    put_store(bucket, "a-store", [
        rec("C1", legalName="call 020 7946 0000"),                     # contact-like name: withheld, then anomalous
        rec("C2", website="info@mail.example.com"),                     # contact-like field: withheld
        rec("C3", incorporationDate=long_date),                         # a date's value is kept, cut short
        rec("C4", legalName="https://example.com"),                     # a name shape's value is kept
    ])
    impact.run(data_bucket=bucket, reports=reports, registry=registry("a"), guard=GUARD, today=TODAY, task=0,
               tasks=1, execution="e", log=lambda e: None)
    report = reports.files["sources/a.json"]
    text = json.dumps(reports.files)
    assert "7946" not in text and "mail.example.com" not in text and STREET not in text and "AB1" not in text
    assert all("value" not in e for e in report["kinds"][CONTACT]["examples"])
    assert all("value" not in e for e in report["kinds"][REQUIRED]["examples"])
    date_examples = report["kinds"]["incorporationDate not a date"]["examples"]
    assert date_examples[0]["value"] == long_date[:EXAMPLE_CHARS]
    assert report["kinds"]["name holding a web address"]["examples"][0]["value"] == "https://example.com"
    for examples in (k["examples"] for k in report["kinds"].values()):
        assert len(examples) <= repair.EXAMPLES_KEPT
        for e in examples:
            assert set(e) <= {"directoryId", "registrationNumber", "kind", "field", "action", "reason", "rule", "value"}
    summary = reports.files["summary.json"]["sources"]["a"]["kinds"]
    assert all(len(k["examples"]) <= impact.SUMMARY_EXAMPLES for k in summary.values())


def test_a_store_without_shards_or_without_a_manifest():
    bucket, reports = ReadOnlyBucket(), FakeReports()
    put_store(bucket, "a-store", [rec("A1")], shards=False)       # a manifest, no shard files
    bucket.objects["b-store/manifest.json"] = json.dumps({"format": FORMAT - 1, "records": 5}).encode()  # stale format
    impact.run(data_bucket=bucket, reports=reports, registry=registry("a", "b", "c"), guard=GUARD, today=TODAY,
               task=0, tasks=1, execution="e", log=lambda e: None)
    a, b, c = (reports.files[f"sources/{s}.json"] for s in "abc")
    assert (a["stored"], a["records"], a["anomalousPct"], a["wouldHold"]) == (True, 0, 0.0, False)
    assert (b["stored"], b["records"]) == (False, 0) and (c["stored"], c["records"]) == (False, 0)
    assert reports.files["summary.json"]["total"]["records"] == 0


def test_tasks_split_the_sources_and_the_summary_is_written_once():
    bucket, reports, events = hand_case(), FakeReports(), []
    reg = registry("a", "b")
    first = impact.run(data_bucket=bucket, reports=reports, registry=reg, guard=GUARD, today=TODAY, task=0, tasks=2,
                       execution="x", log=events.append)
    assert first["summary"] is False and "summary.json" not in reports.files
    assert events[-1]["event"] == "impact-task-done" and events[-1]["waiting"] == 1
    second = impact.run(data_bucket=bucket, reports=reports, registry=reg, guard=GUARD, today=TODAY, task=1, tasks=2,
                        execution="x", log=events.append)
    assert second["summary"] is True and sorted(first["sources"] + second["sources"]) == ["a", "b"]
    again = impact.run(data_bucket=bucket, reports=reports, registry=reg, guard=GUARD, today=TODAY, task=1, tasks=2,
                       execution="x", log=events.append)
    assert again["summary"] is False
    assert [e["event"] for e in events].count("impact-done") == 1
    # A rerun the same day overwrites the day's reports; the old execution's reports never complete the new one.
    rerun = impact.run(data_bucket=bucket, reports=reports, registry=reg, guard=GUARD, today=TODAY, task=0, tasks=2,
                       execution="y", log=events.append)
    assert rerun["summary"] is False


def test_the_largest_stores_are_spread_first():
    stores = [{"store": s} for s in ("big", "mid", "small", "tiny")]
    got = impact.assign(stores, {"big": 100, "mid": 60, "small": 50, "tiny": 5}, 2)
    assert [[s["store"] for s in t] for t in got] == [["big", "tiny"], ["mid", "small"]]
    assert impact.assign(stores, {}, 1)[0] == sorted(stores, key=lambda s: s["store"])


def test_every_production_entity_store_is_covered_and_relationship_stores_skipped():
    reg = pipelines()
    stores, skipped = impact.entity_stores(reg)
    production = [p for p in reg if p["stage"] == "production"]
    assert [s["store"] for s in stores] == [p["store"] for p in production]
    assert "gleif" in {s["store"] for s in stores} and "gleif-rr" not in {s["store"] for s in stores}
    assert {"source": "gleif", "store": "gleif-rr", "why": "relationships: no names or dates, never screened"} in skipped


def test_reports_are_streamed_shard_by_shard():
    bucket = ReadOnlyBucket()
    put_store(bucket, "a-store", [rec(f"R{i}") for i in range(50)])
    reader = impact.StoreReader(bucket, "a-store")
    n = shard_of("R1")
    records = reader.records(n)
    assert not isinstance(records, (list, dict)) and next(records)["directoryId"] in {f"R{i}" for i in range(50)}
    assert gzip.decompress(bucket.objects[f"a-store/records/{n:03d}.jsonl.gz"])  # one shard read at a time


def test_the_control_state_stops_the_replay():
    from lc_core.control import SystemHalted

    def halted():
        raise SystemHalted("system is paused")

    with pytest.raises(SystemHalted):
        impact.run(data_bucket=hand_case(), reports=FakeReports(), registry=registry("a"), guard=GUARD, today=TODAY,
                   task=0, tasks=1, execution="e", gate=halted, log=lambda e: None)


def test_impact_done_goes_into_the_decision_log():
    event = _event("job:anomaly-impact", {"event": "impact-done", "at": "2026-12-27", "sources": 30, "records": 1_000,
                                          "anomalousRecords": 12, "anomalousPct": 1.2, "publishedWithFieldsChanged": 40,
                                          "wouldHold": ["b"], "skipped": 2})
    assert (event.action, event.subject, event.decision) == ("measured", "anomaly impact 2026-12-27", "done")
    assert "12 would be anomalous" in event.reason and "(b)" in event.reason and "no store was changed" in event.reason
