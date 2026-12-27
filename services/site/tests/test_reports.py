"""The admin area's Reports tab (lc_site.reports; owner, 2026-12-27): the anomaly impact replay's reports, read on
the admin page, marked read without a code (recorded), and removed n days after they were read."""

import http.client
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from lc_site import reports
from lc_site.reports import AnomalyImpact, Reports
from lc_site.server import make_server

OWNER = "o@x.test"
SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}
START = datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc)


class Blob:
    def __init__(self, bucket, name):
        self.bucket, self.name = bucket, name

    def exists(self):
        return self.name in self.bucket.objects

    def upload_from_string(self, data, **kw):
        if self.bucket.fail_writes:
            raise OSError("bucket down")
        self.bucket.objects[self.name] = data.encode() if isinstance(data, str) else data

    def download_as_bytes(self):
        return self.bucket.objects[self.name]

    def delete(self):
        self.bucket.deleted.append(self.name)
        del self.bucket.objects[self.name]


class Bucket:
    def __init__(self):
        self.objects, self.deleted, self.lists, self.fail_writes = {}, [], 0, False

    def blob(self, name):
        return Blob(self, name)

    def list_blobs(self, prefix=""):
        self.lists += 1
        return [self.blob(n) for n in sorted(self.objects) if n.startswith(prefix)]

    def put(self, name, data):
        self.objects[name] = json.dumps(data).encode()


def example(kind, field, n, value=None):
    e = {"directoryId": f"LC-{n}", "registrationNumber": f"R{n}", "kind": kind, "field": field,
         "action": "withheld field", "reason": f"why {kind}", "rule": "the rule"}
    if value is not None:
        e["value"] = value
    return e


DATE_KIND = "incorporationDate in the future"
CONTACT = "contact-like value (email or phone)"


def source_report(source, execution, examples=10):
    return {"source": source, "label": source.upper(), "execution": execution, "records": 100, "tombstones": 1,
            "anomalousRecords": 2, "anomalousPct": 2.0, "publishedWithFieldsChanged": 5, "wouldHold": False,
            "kinds": {DATE_KIND: {"actions": {"withheld field": 4}, "reason": "the date is after the run",
                                  "examples": [example(DATE_KIND, "incorporationDate", i, "2999-01-01")
                                               for i in range(examples)]},
                      CONTACT: {"actions": {"withheld field": 1}, "reason": "looked like contact details",
                                "examples": [example(CONTACT, "legalName", 9, "call 020 7946 0000")]}}}


def put_report(bucket, day, execution="exec-1", sources=True):
    summary = {
        "at": day, "execution": execution, "modeNow": "measure", "rules": "lc_ingest.repair Screen, enforce, scope shard",
        "maxAnomalousPct": 30.0,
        "total": {"sources": 2, "records": 300, "tombstones": 1, "anomalousRecords": 52, "anomalousPct": 17.333,
                  "publishedWithFieldsChanged": 9, "wouldHold": ["b"],
                  "kinds": {DATE_KIND: {"actions": {"withheld field": 4}, "reason": "the date is after the run", "sources": 1},
                            CONTACT: {"actions": {"withheld field": 50, "anomalous record": 3},
                                      "reason": "looked like contact details", "sources": 2}},
                  "withheldFields": {"incorporationDate": 4, "legalName": 50}, "passed": {"distinct numbers": 7},
                  "fields": {"incorporationDate": {"withheld field": 4}}},
        "sources": {
            "a": {"label": "Source A", "store": "a-store", "stored": True, "records": 100, "tombstones": 1,
                  "anomalousRecords": 2, "anomalousPct": 2.0, "publishedWithFieldsChanged": 5, "wouldHold": False,
                  "withheldFields": {"incorporationDate": 4}, "passed": {}, "fields": {"incorporationDate": {"withheld field": 4}},
                  "kinds": {DATE_KIND: {"actions": {"withheld field": 4}, "reason": "the date is after the run",
                                        "examples": [example(DATE_KIND, "incorporationDate", i, "2999-01-01") for i in range(3)]},
                            CONTACT: {"actions": {"withheld field": 1}, "reason": "looked like contact details",
                                      "examples": [example(CONTACT, "legalName", 9, "call 020 7946 0000")]}}},
            "b": {"label": "Source B", "store": "b-store", "stored": True, "records": 200, "tombstones": 0,
                  "anomalousRecords": 50, "anomalousPct": 25.0, "publishedWithFieldsChanged": 4, "wouldHold": True,
                  "withheldFields": {"legalName": 49}, "passed": {"distinct numbers": 7}, "fields": {},
                  "kinds": {CONTACT: {"actions": {"withheld field": 49, "anomalous record": 3},
                                      "reason": "looked like contact details", "examples": []}}}},
        "skipped": [{"source": "t", "store": "t-store", "why": "on trial: no production store"}]}
    bucket.put(f"{day}/summary.json", summary)
    bucket.put(f"{day}/done-{execution}.json", {"execution": execution})
    if sources:
        bucket.put(f"{day}/sources/a.json", source_report("a", execution))


class Clock:
    def __init__(self):
        self.now, self.mono = START, 1000.0

    def __call__(self):
        return self.now

    def monotonic(self):
        return self.mono

    def advance(self, **kw):
        delta = timedelta(**kw)
        self.now += delta
        self.mono += delta.total_seconds()


@pytest.fixture
def tab():
    bucket, events, clock = Bucket(), [], Clock()
    page = Reports([AnomalyImpact(bucket)], record=events.append, remove_after_read_days=7, clock=clock,
                   monotonic=clock.monotonic, log=lambda r: None)

    def post(body, headers=SAME_ORIGIN):
        return page.handle(OWNER, headers, json.dumps(body).encode())

    return page, bucket, events, clock, post


def test_reports_are_listed_newest_first_with_their_headline(tab):
    page, bucket, events, clock, post = tab
    put_report(bucket, "2026-12-26")
    put_report(bucket, "2026-12-27")
    bucket.put("2026-12-25/sources/a.json", source_report("a", "x"))  # a day still being written: no summary yet
    bucket.put("notes/other.json", {})  # not a day
    d = page.listing()
    assert [r["id"] for r in d["reports"]] == ["2026-12-27", "2026-12-26"]
    assert d["unread"] == 2 and d["removeAfterReadDays"] == 7 and d["errors"] == []
    first = d["reports"][0]
    assert first["kind"] == "anomaly-impact" and first["read"] is None and first["removeOn"] is None
    assert first["headline"] == {"sources": 2, "records": 300, "anomalousRecords": 52, "anomalousPct": 17.333,
                                 "publishedWithFieldsChanged": 9, "wouldHold": 1}


def test_a_report_in_full(tab):
    page, bucket, events, clock, post = tab
    put_report(bucket, "2026-12-27")
    d = page.report("anomaly-impact", "2026-12-27")
    assert d["total"] == {"sources": 2, "records": 300, "tombstones": 1, "anomalousRecords": 52, "anomalousPct": 17.333,
                          "publishedWithFieldsChanged": 9, "wouldHold": ["b"]}
    assert [k["kind"] for k in d["kinds"]] == [CONTACT, DATE_KIND]  # the biggest first
    contact = d["kinds"][0]
    assert contact["count"] == 53 and contact["sources"] == 2
    assert contact["topSources"] == [{"source": "b", "label": "Source B", "count": 52},
                                     {"source": "a", "label": "Source A", "count": 1}]
    assert d["withheldFields"] == {"incorporationDate": 4, "legalName": 50}
    assert [s["source"] for s in d["sources"]] == ["b", "a"]  # the most anomalous first
    a = d["sources"][1]
    # The source's own report gives up to 10 examples per kind; without it, the summary's 3.
    assert a["examplesFrom"] == "source report" and len(a["kinds"][0]["examples"]) == 10
    assert d["sources"][0]["examplesFrom"] == "summary" and d["sources"][0]["wouldHold"] is True
    assert d["skipped"] == [{"source": "t", "why": "on trial: no production store"}]  # no store names
    assert page.report("anomaly-impact", "2026-12-28") is None
    assert page.report("anomaly-impact", "../etc") is None and page.report("other", "2026-12-27") is None


def test_examples_show_only_their_named_fields_and_a_value_only_where_one_may_be_shown(tab):
    page, bucket, events, clock, post = tab
    put_report(bucket, "2026-12-27", sources=False)
    summary = json.loads(bucket.objects["2026-12-27/summary.json"])
    summary["sources"]["a"]["kinds"][DATE_KIND]["examples"][0]["email"] = "someone@example.test"  # never shown
    bucket.put("2026-12-27/summary.json", summary)
    a = next(s for s in page.report("anomaly-impact", "2026-12-27")["sources"] if s["source"] == "a")
    kinds = {k["kind"]: k for k in a["kinds"]}
    assert kinds[DATE_KIND]["examples"][0]["value"] == "2999-01-01"
    assert "email" not in kinds[DATE_KIND]["examples"][0]
    assert "value" not in kinds[CONTACT]["examples"][0]  # a contact kind's value is never shown
    assert "020 7946" not in json.dumps(page.report("anomaly-impact", "2026-12-27"))


def test_marking_read_needs_no_code_and_is_recorded(tab):
    page, bucket, events, clock, post = tab
    put_report(bucket, "2026-12-27")
    outcome = post({"kind": "anomaly-impact", "id": "2026-12-27"})
    assert outcome.ok and "2027-01-03" in outcome.message
    marker = json.loads(bucket.objects["2026-12-27/read.json"])
    assert marker == {"readAt": "2026-12-27T06:00:00Z", "by": "owner", "version": "exec-1"}  # never the email
    assert events[-1]["action"] == "report-read:anomaly-impact/2026-12-27"
    assert events[-1]["actor"] == f"owner:{OWNER}" and events[-1]["decision"] == "done"
    assert events[-1]["trigger"] == "site" and "code" not in json.dumps(events[-1])
    r = page.listing()["reports"][0]
    assert r["read"] == {"readAt": "2026-12-27T06:00:00Z", "by": "owner"} and r["removeOn"] == "2027-01-03T06:00:00Z"
    assert page.listing()["unread"] == 0
    again = post({"kind": "anomaly-impact", "id": "2026-12-27"})
    assert again.ok and "Already" in again.message and len(events) == 1  # nothing new to record


def test_marking_read_needs_same_origin_json_and_a_real_report(tab):
    page, bucket, events, clock, post = tab
    put_report(bucket, "2026-12-27")
    body = {"kind": "anomaly-impact", "id": "2026-12-27"}
    assert post(body, {"Content-Type": "application/json"}).status == 403
    assert post(body, {"Sec-Fetch-Site": "same-origin"}).status == 415
    assert post({"kind": "anomaly-impact"}).status == 400
    assert post({"kind": "anomaly-impact", "id": "2026-12-28"}).status == 404
    assert post({"kind": "anomaly-impact", "id": "2026-12-27/../x"}).status == 404
    assert post({"kind": "nope", "id": "2026-12-27"}).status == 404
    assert "2026-12-27/read.json" not in bucket.objects and events == []


def test_a_failed_read_mark_is_recorded_as_failed(tab):
    page, bucket, events, clock, post = tab
    put_report(bucket, "2026-12-27")
    bucket.fail_writes = True
    outcome = post({"kind": "anomaly-impact", "id": "2026-12-27"})
    assert outcome.status == 502 and events[-1]["decision"] == "failed"


def test_a_rerun_the_same_day_is_unread_again(tab):
    page, bucket, events, clock, post = tab
    put_report(bucket, "2026-12-27")
    assert post({"kind": "anomaly-impact", "id": "2026-12-27"}).ok
    put_report(bucket, "2026-12-27", execution="exec-2")  # the owner ran it again: a new report
    clock.advance(seconds=reports.CACHE_SECONDS + 1)
    assert page.listing()["reports"][0]["read"] is None
    clock.advance(days=30)
    assert page.sweep(force=True) == [] and "2026-12-27/summary.json" in bucket.objects


def test_a_read_report_is_removed_after_n_days_and_not_before(tab):
    page, bucket, events, clock, post = tab
    put_report(bucket, "2026-12-26")
    put_report(bucket, "2026-12-27")
    assert post({"kind": "anomaly-impact", "id": "2026-12-26"}).ok
    clock.advance(days=7)  # read exactly 7 days ago: not yet more than 7
    assert page.sweep(force=True) == []
    clock.advance(minutes=1)
    removed = page.sweep(force=True)
    assert removed == [{"kind": "anomaly-impact", "id": "2026-12-26", "objects": 4}]
    assert not any(n.startswith("2026-12-26/") for n in bucket.objects)
    assert any(n.startswith("2026-12-27/") for n in bucket.objects)  # never read: kept
    event = events[-1]
    assert event["action"] == "report-removed:anomaly-impact/2026-12-26" and event["actor"] == "service:site"
    assert event["decision"] == "done" and "4 objects" in event["reason"]
    assert [r["id"] for r in page.listing()["reports"]] == ["2026-12-27"]


def test_unread_reports_are_never_removed(tab):
    page, bucket, events, clock, post = tab
    put_report(bucket, "2026-12-27")
    clock.advance(days=365)
    assert page.sweep(force=True) == [] and page.listing()["unread"] == 1 and bucket.deleted == []


def test_the_list_removes_expired_reports_at_most_once_an_hour(tab):
    page, bucket, events, clock, post = tab
    put_report(bucket, "2026-12-26")
    page.listing()  # the first list sweeps
    assert post({"kind": "anomaly-impact", "id": "2026-12-26"}).ok
    clock.advance(days=8)
    page.listing()  # the clock moved more than an hour: this one sweeps
    assert "2026-12-26/summary.json" not in bucket.objects
    put_report(bucket, "2026-12-27")
    assert post({"kind": "anomaly-impact", "id": "2026-12-27"}).ok
    clock.now += timedelta(days=8)  # eight days later by the date, but only seconds by the monotonic clock
    clock.mono += 10
    before = bucket.lists
    page.listing()
    assert "2026-12-27/summary.json" in bucket.objects  # not swept again within the hour
    assert bucket.lists == before + 1  # only the list itself read the bucket


def test_the_setting_defaults_to_seven_days_and_is_checked(tmp_path):
    assert reports.settings({}) == {"remove_after_read_days": 7}
    assert reports.settings({"reports": {}}) == {"remove_after_read_days": 7}
    assert reports.settings({"reports": {"remove_after_read_days": 3}}) == {"remove_after_read_days": 3}
    for bad in (0, 366, "7", True, 1.5):
        with pytest.raises(ValueError):
            reports.settings({"reports": {"remove_after_read_days": bad}})
    config = yaml.safe_load((Path(__file__).resolve().parents[3] / "config" / "site.yaml").read_text())
    assert reports.settings(config) == {"remove_after_read_days": 7}
    assert reports.load(tmp_path / "missing.yaml") == {"remove_after_read_days": 7}


def test_each_kind_is_in_its_own_bucket_named_from_the_project():
    class Client:
        def bucket(self, name):
            return name

    [impact] = reports.buckets_for("proj", Client())
    assert isinstance(impact, AnomalyImpact) and impact.bucket == "proj-anomaly-impact"


def test_the_reports_page_through_the_server():
    def fake_iap(token, audience):
        return OWNER if (token, audience) == ("admin", "admin-aud") else None

    class Snap:
        meta, count, relationship_count = {"date": "d", "snapshotRoot": "r"}, 0, 0

    bucket, events = Bucket(), []
    put_report(bucket, "2026-12-27")
    page = Reports([AnomalyImpact(bucket)], record=events.append, log=lambda r: None)
    srv = make_server(Snap(), [OWNER], "site-aud", ("127.0.0.1", 0), iap=fake_iap, admin_audience="admin-aud",
                      reports=page)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def call(path, token, method="GET", body=None):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers={"X-Goog-IAP-JWT-Assertion": token, **(SAME_ORIGIN if body is not None else {})})
        r = c.getresponse()
        out = r.status, r.read()
        c.close()
        return out

    try:
        assert call("/api/v1/admin/reports", "site")[0] == 403  # the ordinary backend's token: refused
        status, body = call("/api/v1/admin/reports", "admin")
        assert status == 200 and json.loads(body)["unread"] == 1
        status, body = call("/api/v1/admin/reports/anomaly-impact/2026-12-27", "admin")
        assert status == 200 and json.loads(body)["total"]["records"] == 300
        assert call("/api/v1/admin/reports/anomaly-impact/2026-12-28", "admin")[0] == 404
        mark = {"kind": "anomaly-impact", "id": "2026-12-27"}
        assert call("/api/v1/admin/reports/read", "site", "POST", mark)[0] == 403
        status, body = call("/api/v1/admin/reports/read", "admin", "POST", mark)  # no code in the body
        assert status == 200 and json.loads(body)["ok"] is True and events[-1]["decision"] == "done"
        assert json.loads(call("/api/v1/admin/reports", "admin")[1])["unread"] == 0
    finally:
        srv.shutdown()
        srv.server_close()


def test_without_reports_configured_the_page_says_so():
    def fake_iap(token, audience):
        return OWNER

    class Snap:
        meta, count, relationship_count = {}, 0, 0

    srv = make_server(Snap(), [OWNER], "aud", ("127.0.0.1", 0), iap=fake_iap)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        c.request("GET", "/api/v1/admin/reports", headers={"X-Goog-IAP-JWT-Assertion": "t"})
        assert c.getresponse().status == 503
        c.close()
    finally:
        srv.shutdown()
        srv.server_close()
