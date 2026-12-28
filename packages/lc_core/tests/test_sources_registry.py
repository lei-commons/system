"""The sources registry drives every list of sources: its checks and its order."""

import pytest
import yaml

from lc_core.sources import (DEFAULT_PATH, daily_diffs, jobs, merge_order, names, number_schemes, pipelines, stage,
                             trials)


def write(tmp_path, sources):
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "sources": sources}))
    return path


def entry(sid, job, store, records_as, role=None, **extra):
    pipeline = {"stage": "production", "job": job, "store": store, "records_as": records_as, "label": sid.upper(), "refresh": "daily",
                "dataset": f"{sid} data", "attribution": ""}
    if role:
        pipeline["role"] = role
    return {"id": sid, "name": sid, "licence": "CC0", "pipeline": {**pipeline, **extra}}


def test_the_real_registry_is_valid_and_gleif_merges_last():
    built = merge_order()
    assert built[-1]["records_as"] == "gleif" and all(p["role"] == "register" for p in built[:-1])
    assert "ingest-gleif" in jobs() and len(jobs()) == len(set(jobs())) == len(pipelines())
    assert names()["us-co-sos"] == "Colorado Secretary of State"
    assert DEFAULT_PATH.exists()


def test_registers_merge_before_lei_sources_whatever_the_file_order(tmp_path):
    path = write(tmp_path, [entry("gleif", "ingest-gleif", "gleif", "gleif", role="lei"), entry("b", "ingest-b", "b", "b"),
                            {"id": "unbuilt", "name": "x"}, entry("a", "ingest-a", "a", "a")])
    assert [p["records_as"] for p in merge_order(path)] == ["b", "a", "gleif"]
    assert jobs(path) == ["ingest-gleif", "ingest-b", "ingest-a"]  # the cycle keeps the file order


@pytest.mark.parametrize("bad,why", [
    ([entry("a", "ingest-a", "a", "a"), entry("b", "ingest-a", "b", "b")], "already uses job"),
    ([entry("a", "ingest-a", "a", "a"), entry("b", "ingest-b", "a", "b")], "already uses store"),
    ([entry("a", "ingest-a", "a", "a"), entry("b", "ingest-b", "b", "a")], "already uses records_as"),
    ([entry("a", "ingest-a", "a", "a", role="boss")], "role must be"),
    ([{"id": "a", "pipeline": {"job": "ingest-a", "store": "a", "records_as": "a", "label": "A", "refresh": "x",
                               "dataset": "d"}}], "attribution"),
    ([{"id": "a", "pipeline": {"job": "ingest-a", "store": "a", "records_as": "a", "label": "A", "refresh": "x",
                               "attribution": ""}}], "dataset"),
    ([entry("a", "ingest-a", "a", "a", stage=None)], "stage must be trial or production"),
    ([entry("a", "ingest-a", "a", "a", stage="live")], "stage must be trial or production"),
])
def test_bad_registries_are_refused(tmp_path, bad, why):
    with pytest.raises(ValueError, match=why):
        pipelines(write(tmp_path, bad))


def test_number_schemes_are_read_from_the_pipeline_and_absent_means_none(tmp_path):
    schemes = {"NIT": r"[89]\d{8}", "chamber-matrícula": r"\d{1,2}-[1-9]\d{0,9}"}
    path = write(tmp_path, [entry("a", "ingest-a", "a", "a", number_schemes=schemes), entry("b", "ingest-b", "b", "b")])
    assert number_schemes("a", path) == schemes and number_schemes("b", path) == {} and number_schemes("zz", path) == {}
    assert [p["number_schemes"] for p in pipelines(path)] == [schemes, None]


@pytest.mark.parametrize("schemes,why", [
    ({"broken": "(HRB|HRA"}, "number_schemes.broken is not a valid pattern"),
    ({"n": 12}, "must be a pattern"),
    ({"n": ""}, "must be a pattern"),
    ({"(none)": r"\d+"}, "bad scheme name"),
    ({1: r"\d+"}, "bad scheme name"),
    ({}, "non-empty mapping"),
    ([r"\d+"], "non-empty mapping"),
    ({f"s{i}": r"\d" for i in range(11)}, "more than 10"),
])
def test_bad_number_schemes_fail_the_registry_loudly(tmp_path, schemes, why):
    path = write(tmp_path, [entry("a", "ingest-a", "a", "a", number_schemes=schemes)])
    with pytest.raises(ValueError, match=why):
        pipelines(path)
    with pytest.raises(ValueError, match=why):
        number_schemes("a", path)


def test_the_real_registry_declares_colombias_and_germanys_number_schemes():
    assert set(number_schemes("co-rues")) == {"NIT", "chamber-matrícula"}
    assert set(number_schemes("de-offeneregister")) == {"court register number", "OffeneRegister company number"}
    assert number_schemes("gleif") == {}


def test_the_real_registry_declares_the_govuk_analytics_identifier_scheme():
    import re

    (pattern,) = number_schemes("gb-govuk-orgs").values()
    for code in ("D1", "EA74", "PB123", "OT1234"):  # the shapes the 2026-12-27 trial measured
        assert re.fullmatch(pattern, code)
    for wrong in ("", "ABC12", "12", "D12345", "Cabinet Office"):  # a name or another column fails it
        assert not re.fullmatch(pattern, wrong)


DIFFS = {"enabled": False,"page": "https://example.test/download/sabun/", "section": "CSV", "file_date_format": "%Y%m%d",
         "max_per_run": 5, "overlap_days": 7}


def test_daily_diffs_are_read_from_the_pipeline_and_absent_means_none(tmp_path):
    path = write(tmp_path, [entry("a", "ingest-a", "a", "a", daily_diffs=DIFFS), entry("b", "ingest-b", "b", "b")])
    assert daily_diffs("a", path) == DIFFS and daily_diffs("b", path) is None and daily_diffs("zz", path) is None


def test_the_real_registry_has_japans_daily_diffs_off_until_the_first_watched_run():
    config = daily_diffs("jp-nta")
    assert config["enabled"] is False
    assert config["page"].startswith("https://www.houjin-bangou.nta.go.jp/")  # the approved host, no other


@pytest.mark.parametrize("over,why", [
    ({"enabled": "yes"}, "enabled must be a bool"),
    ({"page": "http://example.test/"}, "https"),
    ({"max_per_run": 0}, "max_per_run"),
    ({"max_per_run": True}, "max_per_run must be a int"),
    ({"overlap_days": -1}, "overlap_days"),
    ({"section": None}, "section must be a str"),
])
def test_bad_daily_diffs_are_refused(tmp_path, over, why):
    path = write(tmp_path, [entry("a", "ingest-a", "a", "a", daily_diffs={**DIFFS, **over})])
    with pytest.raises(ValueError, match=why):
        daily_diffs("a", path)


def test_a_source_on_trial_runs_but_never_reaches_the_snapshot(tmp_path):
    path = write(tmp_path, [entry("a", "ingest-a", "a", "a"), entry("t", "ingest-t", "t", "t", stage="trial"),
                            entry("gleif", "ingest-gleif", "gleif", "gleif", role="lei")])
    assert [p["records_as"] for p in merge_order(path)] == ["a", "gleif"]  # the snapshot's sources
    assert [p["id"] for p in trials(path)] == ["t"] and "ingest-t" in jobs(path)
    assert stage("t", path) == "trial" and stage("a", path) == "production" and stage("nope", path) is None


def test_the_real_registry_keeps_new_sources_on_trial():
    # A trial is never merged into the snapshot; which sources are on trial changes with each promotion.
    on_trial = {p["id"] for p in trials()}
    assert not on_trial & {p["id"] for p in merge_order()}
    assert all(p["stage"] == "trial" for p in trials())


def test_an_announced_outage_holds_the_source_until_its_date(tmp_path):
    import datetime

    import pytest

    from lc_core.sources import unavailable
    path = tmp_path / "sources.yaml"
    path.write_text('sources:\n  - id: x\n    unavailable: {until: "2027-01-04", why: "down for maintenance"}\n'
                    '  - id: y\n    unavailable: {until: "2027-01-04"}\n  - id: z\n', encoding="utf-8")
    assert unavailable("x", datetime.date(2026, 12, 25), path) == {"until": "2027-01-04", "why": "down for maintenance"}
    assert unavailable("x", datetime.date(2027, 1, 4), path) is None  # back on its date: the job asks again
    assert unavailable("z", datetime.date(2026, 12, 25), path) is None
    with pytest.raises(ValueError):
        unavailable("y", datetime.date(2026, 12, 25), path)  # an outage always says why
