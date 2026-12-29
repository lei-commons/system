"""Screening every record (owner, 2026-12-26): field fixes first, then withheld fields, then anomalous records; every
trace in the anomaly ledger; production measures by default and changes nothing until it is switched to enforce."""

import gzip
import io
import json
import zipfile
from collections import Counter
from datetime import date

import pytest
from lc_core.allowlist import AllowList
from lc_core.guard import GuardSettings
from lc_core.trial_checks import (ANOMALOUS, CONTACT, EXAMPLE_KINDS, KINDS, PASSED, REASONS, REPAIRED, REPEATED_ID,
                                  REQUIRED, SAME_NAME, WITHHELD)
from lc_ingest import anomaly_ledger, repair
from lc_ingest.quality import Quality
from lc_ingest.repair import Screen, usable_name
from lc_ingest.runner import run_ingest
from lc_ingest.store import decode_records

TODAY = date(2026, 12, 26)
GOOD = {"directoryId": "LE1", "legalName": "GOOD CO", "registrationNumber": "1", "legalJurisdiction": "GB",
        "legalAddress": {"country": "GB", "postalCode": "AB1"}}


def screen(*records, scope="run"):
    s = Screen(TODAY, scope=scope, sink=[].append)
    traces = []
    s.sink = traces.append
    out = [s.record(s.fields(r)) for r in records]
    return s, out, traces


def kinds(s, action):
    return {k.split(": ", 1)[1]: v for k, v in s.counts.items() if k.startswith(action + ": ")}


def test_dates_are_rewritten_when_they_can_be_and_withheld_when_they_cant():
    s, out, traces = screen(
        {**GOOD, "directoryId": "A", "incorporationDate": "2001-02-03T00:00:00Z"},
        {**GOOD, "directoryId": "B", "registrationNumber": "2", "incorporationDate": "20010203"},
        {**GOOD, "directoryId": "C", "registrationNumber": "3", "incorporationDate": "03/02/2001"},
        {**GOOD, "directoryId": "D", "registrationNumber": "4", "incorporationDate": "2999-01-01"},
        {**GOOD, "directoryId": "E", "registrationNumber": "5", "dissolutionDate": "1500-01-01"},
        {**GOOD, "directoryId": "F", "registrationNumber": "6", "incorporationDate": "2010-01-01", "dissolutionDate": "2000-01-01"})
    assert all(r is not None for r in out)  # a withheld date never makes a record anomalous
    assert out[0]["incorporationDate"] == "2001-02-03" and out[1]["incorporationDate"] == "2001-02-03"
    assert "incorporationDate" not in out[2] and "incorporationDate" not in out[3] and "dissolutionDate" not in out[4]
    assert out[5]["incorporationDate"] == "2010-01-01" and "dissolutionDate" not in out[5]
    assert kinds(s, REPAIRED) == {"incorporationDate not a date": 2}
    assert kinds(s, WITHHELD) == {"incorporationDate not a date": 1, "incorporationDate in the future": 1,
                                  "dissolutionDate before 1600": 1, "dissolved before incorporated": 1}
    assert dict(s.withheld_fields) == {"incorporationDate": 2, "dissolutionDate": 2}
    assert {t["value"] for t in traces if t["kind"] == "incorporationDate not a date"} >= {"03/02/2001"}


def test_contact_like_values_are_withheld_and_never_traced():
    s, out, traces = screen({**GOOD, "website": "info@mail.example.com", "otherNames": ["ring +44 20 7946 0000", "GOOD"]},
                            {**GOOD, "directoryId": "LE2", "registrationNumber": "2", "legalName": "call 020 7946 0000"})
    assert out[0] is not None and "website" not in out[0] and out[0]["otherNames"] == ["GOOD"]
    assert out[1] is None  # its name was the contact-like value: no usable name is left
    assert kinds(s, WITHHELD) == {CONTACT: 3} and kinds(s, ANOMALOUS) == {REQUIRED: 1}
    text = json.dumps(traces) + json.dumps(s.examples)
    assert "mail.example" not in text and "7946" not in text  # never a contact-like value, anywhere


def test_a_long_name_is_fixed_first_then_published_as_registered_unless_it_cant_be_indexed():
    spaced = "ACME " + " " * 300 + "LTD"
    joined = "ACME HOLDINGS LIMITED; " + "; ".join(f"TRADING NAME {i}" for i in range(30))
    s, out, _ = screen({**GOOD, "legalName": spaced},
                       {**GOOD, "directoryId": "LE2", "registrationNumber": "2", "legalName": joined},
                       {**GOOD, "directoryId": "LE3", "registrationNumber": "3", "legalName": "X" * 300},
                       {**GOOD, "directoryId": "LE4", "registrationNumber": "4", "legalName": "Y" * 300 + "   Z"},
                       {**GOOD, "directoryId": "LE5", "registrationNumber": "5", "legalName": "Ж" * 1250},
                       {**GOOD, "directoryId": "LE6", "registrationNumber": "6", "legalName": "Ж" * 1251})
    assert out[0]["legalName"] == "ACME LTD"
    assert out[1]["legalName"] == "ACME HOLDINGS LIMITED" and "TRADING NAME 29" in out[1]["otherNames"]
    assert out[2]["legalName"] == "X" * 300 and out[3]["legalName"] == "Y" * 300 + " Z"
    assert out[4]["legalName"] == "Ж" * 1250 and out[5] is None  # 2,500 bytes is indexed, 2,502 isn't
    assert kinds(s, REPAIRED) == {"name longer than 250 characters": 3}
    assert kinds(s, ANOMALOUS) == {"name longer than 250 characters": 1}
    assert s.summary()["passed"] == {"long name as registered": 3}


def test_a_name_of_digits_is_published_as_registered_but_a_placeholder_is_not():
    s, out, traces = screen(*({**GOOD, "directoryId": f"LE{i}", "registrationNumber": str(i), "legalName": name}
                              for i, name in enumerate(("6017991", "18-30", "856731-0", "---", "..", "0"))))
    assert [r and r["legalName"] for r in out] == ["6017991", "18-30", "856731-0", None, None, None]
    assert s.summary()["passed"] == {"name of digits as registered": 3}
    assert kinds(s, ANOMALOUS) == {"name without letters": 2, "name shorter than 2 characters": 1}
    assert not usable_name("6017991") and not usable_name("X" * 251)  # a better name is still preferred over these


def test_a_phone_number_is_never_published_as_a_name_of_digits():
    s, out, _ = screen({**GOOD, "legalName": "020 7946 0000"})
    assert out == [None] and s.summary()["passed"] == {}


@pytest.mark.parametrize("name,kind", [("", "name shorter than 2 characters"), ("X", "name shorter than 2 characters"),
                                       ("--", "name without letters"), ("BAD � CO", "name with undecodable characters (wrong encoding?)")])
def test_an_unusable_name_makes_the_record_anomalous(name, kind):
    s, out, traces = screen({**GOOD, "legalName": name})
    assert out == [None] and kind in kinds(s, ANOMALOUS) and s.anomalous == 1
    assert traces[0]["reason"] == REASONS[kind] and traces[0]["field"] == "legalName"


def test_required_fields_a_jurisdiction_or_a_country():
    no_place = {k: v for k, v in GOOD.items() if k not in ("legalJurisdiction", "legalAddress")}
    s, out, _ = screen(no_place, {**no_place, "directoryId": "LE2", "registrationNumber": "2", "legalAddress": {"country": "FR"}})
    assert out[0] is None and out[1] is not None and kinds(s, ANOMALOUS) == {REQUIRED: 1}


def test_repeats_keep_the_first_and_distinct_numbers_pass():
    s, out, _ = screen(GOOD, {**GOOD, "legalName": "OTHER"},                       # the same directory ID again
                       {**GOOD, "directoryId": "LE2"},                            # same name, place and number
                       {**GOOD, "directoryId": "LE3", "registrationNumber": "9"},  # same name, another number
                       {**GOOD, "directoryId": "LE4", "labels": ["possible-duplicate:LE1"]})  # kept apart (Article 4.2)
    assert [r is not None for r in out] == [True, False, False, True, True]
    assert kinds(s, ANOMALOUS) == {REPEATED_ID: 1, SAME_NAME: 1}
    assert kinds(s, PASSED) == {"distinct numbers": 1, "flagged as a possible duplicate (Article 4.2)": 1}


def test_production_repeats_are_found_within_a_shard():
    s = Screen(TODAY, scope="shard")
    assert s.record(GOOD) is not None and s.record(GOOD) is None
    s.new_shard()
    assert s.record(GOOD) is not None


def test_every_kind_can_be_produced_and_has_a_reason_and_examples_follow_the_value_rules():
    s, _, traces = screen(
        {**GOOD, "website": "a@b.org"}, {**GOOD, "directoryId": "LE1"},
        {**GOOD, "directoryId": "LE2"}, {**GOOD, "directoryId": "LE3", "registrationNumber": "3", "legalName": ""},
        {**GOOD, "directoryId": "LE4", "registrationNumber": "4", "legalName": "--"},
        {**GOOD, "directoryId": "LE5", "registrationNumber": "5", "legalName": "B�D"},
        {**GOOD, "directoryId": "LE6", "registrationNumber": "6", "legalName": "www.x.org CO"},
        {**GOOD, "directoryId": "LE7", "registrationNumber": "7", "legalName": "Y" * 3000},
        {**GOOD, "directoryId": "LE8", "registrationNumber": "8", "legalJurisdiction": None, "legalAddress": {}},
        {**GOOD, "directoryId": "LE9", "registrationNumber": "9", "incorporationDate": "x", "dissolutionDate": "y"},
        {**GOOD, "directoryId": "LE10", "registrationNumber": "10", "incorporationDate": "2999-01-01", "dissolutionDate": "2999-01-01"},
        {**GOOD, "directoryId": "LE11", "registrationNumber": "11", "incorporationDate": "1400-01-01", "dissolutionDate": "1400-01-01"},
        {**GOOD, "directoryId": "LE12", "registrationNumber": "12", "incorporationDate": "2010-01-01", "dissolutionDate": "2000-01-01"})
    produced = {t["kind"] for t in traces}
    # A name holding a web address is published as registered since 2026-12-27 (passed, never traced); the kind stays
    # known for the traces made before.
    assert produced == set(KINDS) - {"name holding a web address"} and set(REASONS) == set(KINDS)
    for t in traces:
        assert ("value" in t) <= (t["kind"] in EXAMPLE_KINDS) and len(t.get("value", "")) <= 60
        assert t["kind"] != CONTACT or "value" not in t


def test_quality_counts_kinds_before_the_fix_and_reports_the_actions():
    q = Quality("x", today=TODAY)
    for r in (GOOD, {**GOOD, "directoryId": "LE2", "registrationNumber": "2", "incorporationDate": "2999-01-01"},
              {**GOOD, "directoryId": "LE3", "registrationNumber": "3", "legalName": "-"}):
        q.add(r)
    out = q.summary()
    assert out["anomalies"] == {"incorporationDate in the future": 1, "name shorter than 2 characters": 1,
                                "name without letters": 1}
    assert out["actions"]["incorporationDate in the future"] == {WITHHELD: 1}
    assert out["anomalousRecords"] == 1 and out["anomalousPct"] == 33.333
    assert out["withheldFields"] == {"incorporationDate": 1}
    assert out["examples"]["name without letters"][0] == {"directoryId": "LE3", "registrationNumber": "3", "field": "legalName",
                                                          "action": ANOMALOUS, "rule": "the legal name is required", "value": "-"}


# ---- the runner: every production writer goes through it ------------------------------------------------------

class MemStore:
    def __init__(self):
        self.manifest, self.shards, self.changes, self.files, self.json = {"records": 0, "processed": []}, {}, {}, {}, {}

    def read_manifest(self):
        return {**self.manifest, "processed": list(self.manifest["processed"])}

    def write_manifest(self, m):
        self.manifest = m

    def read_shard(self, n):
        return dict(self.shards.get(n, {}))

    def write_shard_file(self, n, path):
        with open(path, "rb") as f:
            self.shards[n] = decode_records(f.read())

    def write_changes_file(self, name, path):
        with gzip.open(path, "rt") as f:
            self.changes[name] = [json.loads(line) for line in f]

    def read_json(self, name):
        return self.json.get(name)

    def write_json(self, name, data):
        self.json[name] = json.loads(json.dumps(data))

    def read_text(self, name):
        return self.files.get(name)

    def write_file(self, name, path, content_type):
        with open(path, encoding="utf-8") as f:
            self.files[name] = f.read()

    def records(self):
        return {k: v for shard in self.shards.values() for k, v in shard.items()}


ROWS = ("id,name,jur,inc\n1,ACME LTD,GB,2001-01-01\n2,----,GB,2001-01-01\n3,BETA LTD,GB,2999-01-01\n"
        "4,GAMMA LTD,,2001-01-01\n5,DELTA LTD,GB,20010203\n")


def zipped(text):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("data.csv", text)
    return out.getvalue()


class Download:
    def __init__(self, text):
        self.body = zipped(text)

    def download(self, url, file):
        file.write(self.body)
        return len(self.body)


def read_zipped_csv(binary):
    import csv

    with zipfile.ZipFile(binary) as z, z.open(z.namelist()[0]) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8"))


def mapper(row):
    return {k: v for k, v in {"directoryId": f"LECOZZ{int(row['id']):012d}XX", "legalName": row["name"],
                              "registrationNumber": row["id"], "legalJurisdiction": row["jur"],
                              "incorporationDate": row["inc"]}.items() if v}


def ingest(store, mode, text=ROWS, key="2026-12-26", minimum=0, today=TODAY):
    events = []
    out = run_ingest(gateway=Download(text), store=store, gate=lambda: None, find=lambda g, m=None: (key, "https://x/a.zip", "a.zip"),
                     read=read_zipped_csv, mapper=mapper, source="test", maker="t", allowlist=AllowList.load(), log=events.append,
                     sleep=lambda s: None, guard_settings=GuardSettings(0.9, minimum, (), 30.0, mode), today=today)
    return out, events


def test_measure_never_changes_a_written_record_or_the_record_count(monkeypatch):
    measured = MemStore()
    assert ingest(measured, "measure")[0] == "done"
    unscreened = MemStore()
    monkeypatch.setattr(repair.Screen, "fields", lambda self, r: r)
    monkeypatch.setattr(repair.Screen, "record", lambda self, r: r)
    assert ingest(unscreened, "measure")[0] == "done"
    assert measured.records() == unscreened.records() and len(measured.records()) == 5
    assert measured.manifest["records"] == unscreened.manifest["records"] == 5
    assert measured.changes == unscreened.changes


def test_measure_logs_and_ledgers_what_would_have_been_done():
    store = MemStore()
    out, events = ingest(store, "measure")
    (a,) = [e for e in events if e["event"] == "anomalies"]
    assert out == "done" and a["mode"] == "measure" and a["records"] == 5 and a["anomalousRecords"] == 2
    assert a["anomalousPct"] == 40.0  # over 30%, but measure never holds
    assert a["withheldFields"] == {"incorporationDate": 1}
    assert a["kinds"]["name without letters"]["actions"] == {ANOMALOUS: 1}
    assert a["kinds"]["incorporationDate not a date"]["actions"] == {REPAIRED: 1}
    lines = [json.loads(line) for line in store.files[anomaly_ledger.LINES].splitlines()]
    assert {line["mode"] for line in lines} == {"measure"} and len(lines) == 4
    assert {line["kind"] for line in lines} == {"name without letters", "incorporationDate in the future",
                                                REQUIRED, "incorporationDate not a date"}
    assert all(line["firstSeen"] == line["lastSeen"] == "2026-12-26" for line in lines)
    assert store.records()["LECOZZ000000000003XX"]["incorporationDate"] == "2999-01-01"  # unchanged


def test_enforce_publishes_only_screened_records():
    store = MemStore()
    out, events = ingest(store, "enforce", text=ROWS + "".join(f"{i},CO {i} LTD,GB,2001-01-01\n" for i in range(6, 12)))
    assert out == "done"
    records = store.records()
    assert len(records) == 9 and store.manifest["records"] == 9  # the nameless and the placeless left out
    assert "incorporationDate" not in records["LECOZZ000000000003XX"]  # withheld: in the future
    assert records["LECOZZ000000000005XX"]["incorporationDate"] == "2001-02-03"  # repaired
    assert store.json[anomaly_ledger.SUMMARY]["mode"] == "enforce"


def test_a_newly_promoted_source_enforces_while_the_others_are_measured():
    text = ROWS + "".join(f"{i},CO {i} LTD,GB,2001-01-01\n" for i in range(6, 12))
    kept = {}
    for name, enforced in (("new", {"test"}), ("old", {"another"})):
        store, events = MemStore(), []
        settings = GuardSettings(0.9, 0, (), 30.0, "measure", frozenset(enforced))
        out = run_ingest(gateway=Download(text), store=store, gate=lambda: None,
                         find=lambda g, m=None: ("k", "https://x/a.zip", "a.zip"), read=read_zipped_csv, mapper=mapper,
                         source="test", maker="t", allowlist=AllowList.load(), log=events.append, sleep=lambda s: None,
                         guard_settings=settings, today=TODAY)
        assert out == "done"
        kept[name] = (len(store.records()), [e["mode"] for e in events if e["event"] == "anomalies"])
    assert kept == {"new": (9, ["enforce"]), "old": (11, ["measure"])}


def test_a_published_record_that_turns_anomalous_keeps_its_last_good_version():
    store = MemStore()
    good = "id,name,jur,inc\n" + "".join(f"{i},CO {i} LTD,GB,2001-01-01\n" for i in range(1, 6))
    assert ingest(store, "enforce", text=good, key="k1")[0] == "done"
    assert ingest(store, "enforce", text=good.replace("CO 2 LTD", "X"), key="k2")[0] == "done"
    assert store.records()["LECOZZ000000000002XX"]["legalName"] == "CO 2 LTD" and store.manifest["records"] == 5


def test_enforce_holds_a_run_over_the_anomalous_share_and_keeps_the_last_good_data():
    store = MemStore()
    out, events = ingest(store, "enforce")  # 2 of 5 anomalous: 40% > 30%
    assert out == "held" and store.shards == {} and store.manifest["processed"] == []
    held = [e for e in events if e["event"] == "held"][0]
    assert held["anomalousPct"] == 40.0 and "last good data is kept" in held["reason"]
    assert anomaly_ledger.LINES in store.files  # the reasons are still traced
    assert ingest(MemStore(), "enforce", minimum=100)[0] == "done"  # too few records to judge


def test_the_ledger_carries_first_days_and_drops_kinds_that_went():
    store = MemStore()
    ingest(store, "measure", key="k1")
    store.json[anomaly_ledger.SUMMARY]["kinds"]["name without letters"]["firstSeen"] = "2026-12-20"
    store.files[anomaly_ledger.LINES] = store.files[anomaly_ledger.LINES].replace('"firstSeen": "2026-12-26"', '"firstSeen": "2026-12-20"')
    _, events = ingest(store, "measure", key="k2", text="id,name,jur,inc\n2,----,GB,2001-01-01\n7,NEW CO,GB,2999-01-01\n"
                       "8,PLACELESS,,2001-01-01\n9,X,GB,2001-01-01\n", today=date(2026, 12, 27))
    summary = store.json[anomaly_ledger.SUMMARY]
    assert summary["kinds"]["name without letters"]["firstSeen"] == "2026-12-20"  # carried while it keeps showing
    assert summary["kinds"]["incorporationDate in the future"]["firstSeen"] == "2026-12-26"
    assert summary["kinds"][REQUIRED]["firstSeen"] == "2026-12-26"
    assert "incorporationDate not a date" not in summary["kinds"]  # gone: dropped, so it would start again
    (a,) = [e for e in events if e["event"] == "anomalies"]
    assert a["newKinds"] == ["name shorter than 2 characters"]  # flagged for the fixer
    line = [json.loads(x) for x in store.files[anomaly_ledger.LINES].splitlines() if '"name without letters"' in x][0]
    assert line["firstSeen"] == "2026-12-20" and line["lastSeen"] == "2026-12-27" and line["publish"] == "k2"
    assert sorted(summary["history"]) == ["2026-12-26", "2026-12-27"]


def test_a_source_read_in_several_files_a_day_keeps_every_file_s_lines():
    store = MemStore()
    ingest(store, "measure", key="part-1")
    ingest(store, "measure", key="part-2", text="id,name,jur,inc\n12,----,GB,2001-01-01\n")
    summary = store.json[anomaly_ledger.SUMMARY]
    assert sorted(summary["runs"]) == ["part-1", "part-2"] and summary["records"] == 6
    assert summary["kinds"]["name without letters"]["count"] == 2 and summary["anomalousRecords"] == 3
    assert {json.loads(x)["publish"] for x in store.files[anomaly_ledger.LINES].splitlines()} == {"part-1", "part-2"}


def test_relationships_are_left_as_mapped():
    store = MemStore()
    events = []
    out = run_ingest(gateway=Download("id,name,jur,inc\n1,,,\n"), store=store, gate=lambda: None,
                     find=lambda g, m=None: ("k", "https://x/a.zip", "a.zip"), read=read_zipped_csv,
                     mapper=lambda row: {"directoryId": "LECOZZ000000000001XX"}, source="test", maker="t",
                     allowlist=AllowList.load(), log=events.append, sleep=lambda s: None, kind="relationship",
                     guard_settings=GuardSettings(0.9, 0, (), 30.0, "enforce"), today=TODAY)
    assert out == "done" and not [e for e in events if e["event"] == "anomalies"] and store.files == {}


def test_counts_feed_the_screen():
    counts = Counter()
    s = Screen(TODAY, counts=counts)
    s.record(s.fields({**GOOD, "legalName": ""}))
    assert counts == Counter({f"{ANOMALOUS}: name shorter than 2 characters": 1})


# ---- the replay's fixes (2026-12-27): own numbers, lost apostrophes, web-address names ----

def test_a_name_holding_a_web_address_is_published_as_registered():
    s, out, _ = screen({**GOOD, "legalName": "WWW.CRICKET.COM.AU PTY LTD"})
    assert out[0]["legalName"] == "WWW.CRICKET.COM.AU PTY LTD" and s.anomalous == 0
    assert s.summary()["passed"] == {"name holding a web address": 1}


def test_a_numbered_company_keeps_its_name_but_other_numbers_are_still_withheld():
    numbered = {**GOOD, "legalName": "084 013 310 PTY LTD", "registrationNumber": "084013310"}
    other = {**GOOD, "directoryId": "LE2", "legalName": "084 013 310 PTY LTD", "registrationNumber": "999999999"}
    s, out, traces = screen(numbered, other)
    assert out[0]["legalName"] == "084 013 310 PTY LTD"
    assert out[1] is None and kinds(s, ANOMALOUS) == {REQUIRED: 1} and kinds(s, WITHHELD) == {CONTACT: 1}
    assert "084 013" not in json.dumps(traces)


def test_a_long_name_joined_with_y_o_is_split():
    # A Colombian name over 250 characters listing the company's other names with "Y/O" (and/or), 2026-12-28.
    long = "INVERSIONES PRACTICAS INVERPRAC LTDA Y/O " + "INVERPRAC INMOBILIARIA " * 12 + "LTDA"
    s, out, _ = screen({**GOOD, "legalName": long}, {**GOOD, "directoryId": "LE2", "registrationNumber": "2",
                                                       "legalName": "PEREZ Y/O GOMEZ ABOGADOS"})
    assert len(long) > 250
    assert out[0]["legalName"] == "INVERSIONES PRACTICAS INVERPRAC LTDA"
    assert out[0]["otherNames"] == [("INVERPRAC INMOBILIARIA " * 12 + "LTDA").strip()]
    assert out[1]["legalName"] == "PEREZ Y/O GOMEZ ABOGADOS"  # a short name is never split


def test_a_lost_apostrophe_is_restored_and_other_replacement_characters_stay_anomalous():
    s, out, traces = screen({**GOOD, "legalName": "Tina\ufffds Restaurant Bar and Grill LLC", "otherNames": ["O\ufffdBRIEN LLC"]},
                            {**GOOD, "directoryId": "LE2", "registrationNumber": "2", "legalName": "BAD \ufffd CO"})
    assert out[0]["legalName"] == "Tina's Restaurant Bar and Grill LLC" and out[0]["otherNames"] == ["O'BRIEN LLC"]
    assert out[1] is None
    assert kinds(s, REPAIRED) == {"name with undecodable characters (wrong encoding?)": 2}
    assert kinds(s, ANOMALOUS) == {"name with undecodable characters (wrong encoding?)": 1}


def test_a_lost_accent_before_re_is_not_taken_for_an_apostrophe():
    # A French -ière is no contraction (a trial's other name, 2026-12-28); "re" is one only after they, we and you.
    s, out, _ = screen({**GOOD, "otherNames": ["Larivi\ufffdre Construction (Ontario) Ltd."]},
                       {**GOOD, "directoryId": "LE2", "registrationNumber": "2", "legalName": "They\ufffdre Here LLC"})
    assert out[0]["otherNames"] == ["Larivi\ufffdre Construction (Ontario) Ltd."]
    assert out[1]["legalName"] == "They're Here LLC"
    assert kinds(s, REPAIRED) == {"name with undecodable characters (wrong encoding?)": 1}
