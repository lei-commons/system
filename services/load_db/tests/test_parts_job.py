"""load-db keeping each source's own values beside the directory (``load.parts``), end to end: the real job on buckets that hold
v2 and v3 of the same made-up days. The directory must come out the same whatever happens to v3."""

import json
from dataclasses import replace

import pytest
from test_parts import (DAYS, DSN, ManyWays, built, check_parts, date, expected, manifest, psycopg, pytestmark, rows)  # noqa: F401

from lc_core.publishing import load as load_settings
from lc_directory import parts
from lc_publish.testing import FakeBucket

from load_db.job import run

READER = "site_reader"


class Job:
    def __init__(self, days):
        self.days, self.bucket = days, FakeBucket()
        self.settings = replace(load_settings().load, parts="beside", incremental_max_fraction=1.0)
        for which, prefix in (("v2", ""), ("v3", "v3/")):
            root = days.mirror(which)
            for path in root.rglob("*"):
                if path.is_file():
                    self.bucket.blob(prefix + str(path.relative_to(root))).upload_from_filename(str(path))
        with psycopg.connect(DSN, autocommit=True) as conn:
            conn.execute("DROP SCHEMA IF EXISTS live CASCADE")
            conn.execute(f"DO $$ BEGIN CREATE ROLE {READER}; EXCEPTION WHEN duplicate_object THEN NULL; END $$")

    def run(self, n, **over):
        """The load on the evening of day n. Returns the events about the parts, after checking the directory itself."""
        events = []
        self.bucket.blob("latest.json").upload_from_string(json.dumps({"schemaVersion": 2, "date": date(n)}))
        outcome = run(bucket=self.bucket, connect=lambda: psycopg.connect(DSN), readers=[READER], gate=lambda: None,
                      log=events.append, settings=replace(self.settings, **over))
        assert outcome in ("loaded", "already-loaded") and rows() == expected(self.days, n)
        self.mode = next((e["mode"] for e in events if e["event"] == "loaded"), None)
        return [e for e in events if e["event"].startswith("parts-")]

    def objects(self, n, kind="changes"):
        return [f["object"] for d in manifest(self.days, "v3", n)["datasets"] for f in d["changes"]["files"]]


def names(events):
    return [e["event"] for e in events]


def held():
    with psycopg.connect(DSN) as conn:
        return parts.held(conn)


@pytest.fixture
def job(built):  # noqa: F811
    return Job(built)


def test_off_it_touches_nothing(built, job):  # noqa: F811
    assert load_settings().load.parts == "off"
    assert job.run(1, parts="off") == [] and job.run(2, parts="off") == [] and held() is None


def test_filled_once_then_kept_day_by_day(built, job):  # noqa: F811
    assert names(job.run(1)) == ["parts-waiting"] and held() is None  # the full load leaves it to the next run
    got = job.run(1)
    assert names(got) == ["parts-filled"] and got[0]["linked"] == manifest(built, "v3", 1)["linked"]["records"]
    check_parts(built, 1)
    for n in range(2, DAYS + 1):
        assert names(job.run(n)) == ["parts-kept"] and job.mode == "incremental"
        check_parts(built, n)
    assert names(job.run(DAYS)) == ["parts-kept"]  # run again, nothing to do
    with psycopg.connect(DSN) as conn:
        conn.execute(f"SET ROLE {READER}")
        for table in parts.TABLE_NAMES:
            assert conn.execute(f"SELECT count(*) FROM live.{table}").fetchone()[0]


def test_several_days_at_once(built, job):  # noqa: F811
    job.run(1), job.run(1)
    assert names(job.run(5)) == ["parts-kept"]
    check_parts(built, 5)


def test_switched_on_later_it_fills_after_that_days_load(built, job):  # noqa: F811
    job.run(1, parts="off"), job.run(2, parts="off")
    assert names(job.run(3)) == ["parts-filled"] and job.mode == "incremental"
    check_parts(built, 3)


def test_a_day_without_v3(built, job):  # noqa: F811
    job.run(1), job.run(1)
    kept = job.bucket.objects.pop(f"v3/{date(2)}/manifest.json")
    assert names(job.run(2)) == ["parts-waiting"]
    assert held()["date"] == date(1)  # not the directory's day, so the site doesn't use them
    job.bucket.objects[f"v3/{date(2)}/manifest.json"] = kept
    assert names(job.run(3)) == ["parts-filled"]
    check_parts(built, 3)


def test_damaged_v3_files_leave_the_directory_alone(built, job):  # noqa: F811
    job.run(1), job.run(1)
    name = f"v3/{job.objects(2)[0]}"
    good = job.bucket.objects[name]["data"]
    job.bucket.objects[name]["data"] = good[:-10] + b"damaged!!!"
    got = job.run(2)
    assert names(got) == ["parts-stale", "parts-failed"] and job.mode == "incremental"
    assert got[0]["error"] == got[1]["error"] == "DamagedFile" and got[1]["reason"] == "DamagedFile"
    assert held()["stale"]
    job.bucket.objects[name]["data"] = good
    assert names(job.run(2)) == ["parts-filled"]  # mended by the next run, with nothing else to load
    check_parts(built, 2)


def test_a_v3_day_that_doesnt_follow_the_one_held(built, job):  # noqa: F811
    job.run(1), job.run(1)
    with psycopg.connect(DSN) as conn:
        conn.execute("UPDATE live.meta_v3 SET snapshot_root = 'sha256:another'")
    got = job.run(2)
    assert names(got) == ["parts-stale", "parts-filled"] and "doesn't follow the day" in got[0]["reason"]
    check_parts(built, 2)


def test_a_full_reload_leaves_the_parts_to_the_next_run(built, job):  # noqa: F811
    job.run(1), job.run(1)
    assert names(job.run(3, incremental=False)) == ["parts-waiting"] and job.mode == "full" and held() is None
    assert names(job.run(3)) == ["parts-filled"]
    check_parts(built, 3)
