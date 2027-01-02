"""The final check-in keeps the issue register (lc_core.issues) and each open issue's evidence (checkin.evidence)."""

from lc_core import issues

from checkin import evidence
from test_checkin import DAY, GOOD_JOBS, SETTINGS, FakeCloud, entry, go

RULES = issues.load()
SETTINGS_ISSUES = {**SETTINGS, "issues": RULES}
SOURCES = [{"id": "gleif", "job": "ingest-gleif", "label": "GLEIF", "stage": "production"},
           {"id": "au-asic", "job": "ingest-au", "label": "ASIC (Australia)", "stage": "production", "image": "ingest-bulk"},
           {"id": "us-fl-dos", "job": "ingest-us-fl", "label": "Florida", "stage": "trial", "image": "ingest-bulk"}]
TRACE = [
    "Traceback (most recent call last):",
    '  File "/usr/local/lib/python3.12/site-packages/ingest_bulk/job.py", line 254, in main',
    "    outcome = run(profile, gateway, store, allowlist=allowlist, log=logged)",
    '  File "/usr/local/lib/python3.12/site-packages/lc_core/fetch.py", line 90, in open',
    "    raise busy.error from None",
    "lc_core.fetch.FetchError: https://data.gov.au/data/api/3/action/package_show?id=asic-companies answered 503",
]


class Cloud(FakeCloud):
    def __init__(self, register=None, job_logs=(), **kw):
        super().__init__(**kw)
        self.register, self.job_logs, self.written, self.queries = register or {}, list(job_logs), {}, []

    def entries(self, query, limit=3000):
        if 'resource.labels.job_name="ingest-au"' in query:
            self.queries.append(query)
            return self.job_logs
        return super().entries(query, limit)

    def read_issues(self):
        return self.register

    def write_control(self, name, data):
        self.written[name] = data
        if name == issues.OBJECT:
            self.register = data

    def write_issues(self, register):
        self.write_control(issues.OBJECT, register)


def final(cloud):
    import json

    from checkin import job
    argv = ["--stage", "final", "--execution", "abc", "--ended", "2026-11-29T05:41:00Z", "--failed", json.dumps(["ingest-au"]),
            "--stopped", "", "--recovery", "false"]
    seen = []
    from test_checkin import FINAL
    out = job.run(cloud, job.parse(argv), FINAL, SOURCES, SETTINGS_ISSUES, record=seen.append)
    return out, seen


AU_DOWN = GOOD_JOBS + [entry("ingest-au", {"event": "failed", "error": "FetchError", "status": 503})]
AU_FLOW = [{"event": "source-failed", "job": "ingest-au", "round": r} for r in range(6)]


def test_a_source_down_all_day_is_attention_held_and_tracked_with_its_evidence():
    logs = [{"jsonPayload": {"event": "failed", "error": "FetchError", "status": 503,
                             "message": "https://data.gov.au/data/api/3/action/package_show?id=asic-companies answered 503"},
             "timestamp": "2026-11-29T03:00:00Z", "labels": {"run.googleapis.com/execution_name": "ingest-au-x1"}}]
    logs += [{"textPayload": line, "timestamp": "2026-11-29T03:00:01Z"} for line in TRACE]
    cloud = Cloud(jobs=AU_DOWN, flow=AU_FLOW, job_logs=logs)
    out, seen = final(cloud)
    assert out["verdict"] == "attention", out["issues"]
    assert "ASIC (Australia) was down or unreachable on all 7 tries (FetchError, HTTP 503)" in out["issues"]
    reg = cloud.register
    key = "source:au-asic:FetchError-503"
    assert reg["issues"][key]["class"] == "outside" and reg["holds"]["au-asic"]["since"] == DAY
    assert reg["issues"][key]["evidence"] == f"issues/{key}/{DAY}.json"
    bundle = cloud.written[f"issues/{key}/{DAY}.json"]
    assert bundle["issue"]["key"] == key and bundle["issue"]["job"] == "ingest-au"
    assert bundle["events"][0]["message"] == "https://data.gov.au/data/api/3/action/package_show answered 503"  # no query
    assert bundle["exception"]["type"] == "FetchError" and "?" not in bundle["exception"]["message"]
    assert bundle["frames"] == ["ingest_bulk/job.py:254 in main", "lc_core/fetch.py:90 in open", "-- FetchError"]
    events = [e["event"] for e in seen]
    assert {"issue-opened", "source-held", "issue-register"} <= set(events) and "issues-need-owner" not in events
    # and the snapshot's one unmapped status word (the fixture's manifest): ours to map
    assert "open issues 2 (1 ours, 1 outside)" in out["other"] and "quality:snapshot:statusUnmapped" in reg["issues"]
    register_event = next(e for e in seen if e["event"] == "issue-register")
    assert register_event["holds"] == ["au-asic"] and key in [i["key"] for i in register_event["issues"]]


def test_a_source_that_recovered_within_the_day_is_no_issue():
    flow = [{"event": "source-failed", "job": "ingest-au", "round": 0}]
    jobs = GOOD_JOBS + [entry("ingest-au", {"event": "done", "source": "au-asic", "new_records": 1})]
    cloud = Cloud(jobs=jobs, flow=flow)
    import json

    from checkin import job
    from test_checkin import FINAL
    argv = ["--stage", "final", "--execution", "abc", "--ended", "2026-11-29T05:41:00Z", "--failed", "[]",
            "--stopped", "", "--recovery", "false"]
    seen = []
    job.run(cloud, job.parse(argv), FINAL, SOURCES, SETTINGS_ISSUES, record=seen.append)
    assert "au-asic" not in json.dumps(cloud.register)
    assert [i["key"] for i in issues.open_issues(cloud.register)] == ["quality:snapshot:statusUnmapped"]


def test_an_issue_for_the_owner_is_emailed_the_day_it_opens():
    jobs = GOOD_JOBS + [entry("ingest-us-fl", {"event": "waiting-for-credential", "source": "us-fl-dos"})]
    cloud = Cloud(jobs=jobs)
    _, seen = final(cloud)
    alert = next(e for e in seen if e["event"] == "issues-need-owner")
    assert alert["count"] == 1 and "Data sources" in alert["items"] and alert["subject"].endswith("1 issue(s) need action")


def test_an_unreadable_register_is_never_overwritten():
    class Broken(Cloud):
        def read_issues(self):
            raise OSError("no")
    cloud = Broken(jobs=AU_DOWN, flow=AU_FLOW)
    out, seen = final(cloud)
    assert cloud.written == {} and any(e["event"] == "issue-register-failed" for e in seen)
    assert out["event"] == "checkin-report"


def test_without_the_register_settings_the_report_is_as_before():
    out, seen = go(FakeCloud())
    assert [e["event"] for e in seen] == ["checkin-report"]


def test_scrub_keeps_our_words_and_takes_out_values():
    text = "bad date '1999-01-01' for jane@example.org at https://h.example/p/q?token=abc, phone +44 20 7946 0958"
    assert evidence.scrub(text) == "bad date '<value>' for <email> at https://h.example/p/q, phone <digits>"
    assert evidence.frame('File "/usr/lib/python3.12/runpy.py", line 88, in _run_code') == "runpy.py:88 in _run_code"
    assert evidence.frame("    raise busy.error from None") is None


def test_a_dropped_snapshot_v3_is_an_issue_of_ours():
    dropped = entry("build-snapshot", {"event": "v3-dropped", "date": DAY, "reason": "Broken"})
    cloud = Cloud(jobs=GOOD_JOBS + [dropped])
    out, _ = final(cloud)
    issue = next(v for k, v in cloud.register["issues"].items() if "v3" in k)
    assert issue["class"] == "ours" and "v3-dropped" in str(issue) and "v3 (shadow)" in out["issues"]
