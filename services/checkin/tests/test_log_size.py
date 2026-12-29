"""The check-in's log lines stay one structured entry: a report too long for the logs is trimmed, never lost as text
(2026-12-28: a day's report outgrew the line limit, and the email, the status report and the next day's
"already reported?" test all missed it)."""

import json

from checkin import job


def trial(i: int, examples: int = 3) -> dict:
    kind = {"count": 10, "pct": 0.1, "reason": "a required field is missing", "windowDay": 1,
            "examples": [{"directoryId": f"ID{i}{n}", "registrationNumber": "9" * 10, "field": "legalName",
                          "rule": "the legal name is required", "value": "É" * 60} for n in range(examples)]}
    return {"id": f"src-{i}", "job": f"ingest-{i}", "records": 1000, "anomalousPct": 0.1, "checks": {"measured": True},
            "anomalyKinds": {f"kind {k}": dict(kind) for k in range(8)},
            "legalForms": [[f"form {n}", n] for n in range(40)], "statusWords": [[f"word {n}", n] for n in range(40)]}


def report(trials: int) -> dict:
    return {"event": "checkin-report", "day": "2026-12-28", "verdict": "attention", "subject": "s", "issues": "i",
            "details": {"trials": [trial(i) for i in range(trials)], "sources": [], "github": []}}


def size(record) -> int:
    return len(json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def test_a_small_record_is_unchanged():
    small = report(1)
    assert job.fit(small) is small


def test_a_long_report_is_trimmed_under_the_limit_and_says_so():
    big = report(40)
    assert size(big) > job.LOG_LINE_MAX
    out = job.fit(big)
    assert size(out) <= job.LOG_LINE_MAX
    assert out["trimmed"][0] == "anomaly examples"
    assert out["subject"] == "s" and out["issues"] == "i" and out["event"] == "checkin-report"
    assert big["details"]["trials"][0]["anomalyKinds"]["kind 0"]["examples"], "the caller's record is not changed"


def test_trimming_stops_at_the_first_step_that_fits():
    big = report(14)
    out = job.fit(big, limit=size(big) - 1)
    assert out["trimmed"] == ["anomaly examples"]
    assert out["details"]["trials"][0]["anomalyKinds"]["kind 0"]["count"] == 10
    assert len(out["details"]["trials"][0]["legalForms"]) == 40


def test_the_trials_keep_their_ids_and_checks_when_rows_must_go():
    out = job.fit(report(60), limit=8_000)
    assert "trial rows" in out["trimmed"] or "all details" in out["trimmed"]
    if out["trimmed"][-1] == "trial rows":
        assert out["details"]["trials"][0] == {"id": "src-0", "job": "ingest-0", "records": 1000,
                                               "anomalousPct": 0.1, "checks": {"measured": True}}
    assert size(out) <= 8_000


def test_log_prints_one_compact_json_line(capsys):
    job.log(report(40))
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) <= job.LOG_LINE_MAX
    assert json.loads(lines[0])["event"] == "checkin-report"
