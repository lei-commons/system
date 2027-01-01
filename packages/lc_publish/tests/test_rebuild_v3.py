"""Rebuilding v3 from its published files, its light check, and the proof that it is v2."""

import hashlib
import json
import shutil

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from lc_core import snapshot_v3 as v3
from lc_core.snapshot_format import FormatError

from lc_publish import rebuild_v3 as r3
from lc_publish.datasets import snapshot_root
from lc_publish.rebuild import BucketStore, DirStore, VerifyError
from lc_publish.shards import shard_of
from lc_publish.testing import FakeBucket
from v3_days import SHARDS, Days

FIRST, LAST = "2027-02-01", "2027-02-04"


def quiet(_):
    pass


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """Four days: a full snapshot and three days of changes."""
    days = Days(tmp_path_factory.mktemp("v3"))
    lone = {"directoryId": "LONE", "lei": "L" * 20, "legalName": "LONE", "legalJurisdiction": "MT"}
    days.world.sources["gleif"]["LONE"] = lone
    for n in range(4):
        if n:
            days.world.mutate(size=0.03)
        if n == 2:
            del days.world.sources["gleif"]["LONE"]  # empties MT/gleif
        days.build()
        days.publish()
    return days


@pytest.fixture
def days(built, tmp_path):
    """A copy whose files a test may damage."""
    for which in ("v2", "v3"):
        shutil.copytree(built.mirror(which), tmp_path / f"bucket-{which}")
    copy = Days(tmp_path, world=built.world)
    copy.v2, copy.v3 = built.v2, built.v3
    return copy


def store(days, which="v3"):
    return DirStore(days.mirror(which))


def prove(days, date=LAST):
    return r3.prove(store(days), store(days, "v2"), date, log=quiet)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rewrite(days, date, dataset, change, which="changes", header=None):
    """Change the rows of a dataset's first file (``change``: a function of its rows, in place) and give it the right
    SHA-256 and count, as someone able to edit the manifest would."""
    root = days.mirror("v3")

    def edit(m):
        d = next(d for d in m["datasets"] if d["header"]["dataset"] == dataset)
        f = (d["changes"]["files"] if which == "changes" else d["files"])[0]
        path = root / f["object"]
        table = pq.read_table(path)
        rows = table.to_pylist()
        change(rows)
        schema = table.schema.with_metadata(v3.metadata(header)) if header else table.schema
        pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)
        f["records"], f["sha256"] = len(rows), "sha256:" + digest(path)
        if which != "changes":
            f["object"] = f"parts/{digest(path)}.parquet"
            path.rename(root / f["object"])
    days.manifest(date, edit)


def test_every_day_rebuilds_dataset_by_dataset(days, built):
    """R1."""
    for n in range(1, 5):
        report = r3.rebuild(store(days), f"2027-02-{n:02d}", log=quiet)
        assert report["ok"] and report["complete"] and len(report["days"]) == n
        m = days.manifest(f"2027-02-{n:02d}")
        assert report["rows"] == sum(d["records"] for d in m["datasets"]) and report["snapshotRoot"] == m["snapshotRoot"]


def test_one_dataset_can_be_rebuilt_alone(days):
    """It reads no other dataset's files: with all the others gone, it still rebuilds."""
    for path in days.mirror("v3").rglob("*.parquet"):
        if v3.read_metadata(pq.read_schema(path).metadata)["dataset"] != "GB/gb-coh":
            path.unlink()
    report = r3.rebuild(store(days), LAST, datasets=["GB/gb-coh"], log=quiet)
    assert report["datasets"] == 1 and not report["complete"]
    with pytest.raises(VerifyError, match="is missing"):
        r3.rebuild(store(days), LAST, log=quiet)
    with pytest.raises(VerifyError, match="no such dataset"):
        r3.rebuild(store(days), LAST, datasets=["GB/nobody"], log=quiet)


def test_the_rebuilt_files_are_a_full_snapshot_of_that_day(days, tmp_path):
    r3.rebuild(store(days), LAST, out=tmp_path / "out", log=quiet)
    m = days.manifest(LAST)
    for d in m["datasets"]:
        rows = []
        for f in d["files"]:
            path = tmp_path / "out" / f["name"]
            assert v3.read_metadata(pq.read_schema(path).metadata) == d["header"]
            rows += pq.read_table(path).to_pylist()
        assert len(rows) == d["records"]
        assert {r["sources"] for r in rows if "sources" in r} <= {d["header"]["source"]["id"]} or d["header"]["kind"] == v3.LINKS


def test_v3_put_back_together_is_v2_every_day(days):
    """The main proof, from the published files alone."""
    for n in range(1, 5):
        report = prove(days, f"2027-02-{n:02d}")
        assert report["ok"] and report["single"] > 300 and report["several"] > 40
        assert report["records"] == report["single"] + report["several"] + report["merged"]


def test_the_light_check_passes_and_reads_no_full_files(days):
    shutil.rmtree(days.mirror("v3") / "parts")
    report = r3.check_chain(store(days), LAST, log=quiet)
    assert report["days"] == ["2027-02-01", "2027-02-02", "2027-02-03", "2027-02-04"] and report["changeRows"] > 50


def test_a_damaged_file_is_found(days):
    path = next(p for p in sorted((days.mirror("v3") / "parts").iterdir()))
    path.write_bytes(path.read_bytes()[:-1] + b"x")
    with pytest.raises(VerifyError, match="SHA-256"):
        r3.rebuild(store(days), LAST, log=quiet)
    changed = next(p for p in sorted((days.mirror("v3") / "2027-02-02").rglob("changes-*.parquet")))
    changed.write_bytes(changed.read_bytes()[:-1] + b"x")
    with pytest.raises(VerifyError, match="SHA-256"):
        r3.check_chain(store(days), LAST, log=quiet)


def test_a_changed_value_is_found_by_the_rebuild_and_by_the_proof(days):
    """Even when the file's checksum in the manifest was changed to match."""
    rewrite(days, FIRST, "GB/gb-coh", lambda rows: rows[0].update(legalName="ANOTHER NAME"), which="files")
    for n in (1, 4):
        with pytest.raises(VerifyError, match="GB/gb-coh: .* records, root"):
            r3.rebuild(store(days), f"2027-02-{n:02d}", log=quiet)
    with pytest.raises(VerifyError, match="v3 isn't v2: record .*: legalName") as found:
        prove(days)
    assert "ANOTHER NAME" not in str(found.value)  # a log never shows a record's values


@pytest.mark.parametrize("field, value", [("preferred", None), ("sources", "gb-coh")])
def test_a_wrong_link_is_found_by_the_proof(days, field, value):
    rewrite(days, FIRST, "GB/lei-commons", lambda rows: [r.update({field: value}) for r in rows], which="files")
    with pytest.raises(VerifyError, match="v3 isn't v2"):
        prove(days)


def test_a_record_missing_from_either_is_found_by_the_proof(days):
    """One record gets another ID, so every count still agrees."""
    def rename(rows):
        old = rows[5]["directoryId"]
        rows[5]["directoryId"] = next(f"{old}{i}" for i in range(10_000) if shard_of(f"{old}{i}") % SHARDS == shard_of(old) % SHARDS)
    rewrite(days, FIRST, "BR/br-rfb", rename, which="files")
    said = []
    with pytest.raises(VerifyError, match="only in v2"):
        r3.prove(store(days), store(days, "v2"), FIRST, log=said.append)
    assert [p.rsplit(": ", 1)[1] for p in json.loads(said[0])["problems"]] == ["only in v2", "only in v3"]


def test_the_proof_needs_the_same_day_and_counts_from_v2(days):
    with pytest.raises(VerifyError, match="no v2 manifest"):
        r3.prove(store(days), DirStore(days.tmp / "nowhere"), LAST, log=quiet)
    path = days.mirror("v2") / LAST / "manifest.json"
    m = json.loads(path.read_text())
    path.write_text(json.dumps({**m, "records": m["records"] + 1}))
    with pytest.raises(VerifyError, match="records in v3"):
        prove(days)


def test_a_row_in_the_wrong_dataset_is_found(days):
    """A source's record put into another source's dataset would pass under the wrong licence."""
    for field, value, why in (("sources", "gleif", "is from gleif"), ("country", "FR", "is in FR")):
        rewrite(days, FIRST, "GB/gb-coh", lambda rows: rows[0].update({field: value}), which="files")
        with pytest.raises(VerifyError, match=why):
            r3.rebuild(store(days), FIRST, datasets=["GB/gb-coh"], log=quiet)
        rewrite(days, FIRST, "GB/gb-coh", lambda rows: rows[0].update(sources="gb-coh", country="GB"), which="files")


def test_a_file_with_another_licence_in_it_is_found(days):
    header = next(d["header"] for d in days.v3["datasets"] if d["header"]["dataset"] == "GB/gb-coh")
    other = {**header, "licence": {**header["licence"], "name": "Another licence"}}
    rewrite(days, FIRST, "GB/gb-coh", lambda rows: None, which="files", header=other)
    with pytest.raises(VerifyError, match="own header isn't its dataset's"):
        r3.rebuild(store(days), FIRST, log=quiet)


def test_change_files_that_dont_fit_are_found(days):
    """Out of order, of an unknown kind, or not what the counts say."""
    date = "2027-02-02"
    for change, why in ((lambda rows: rows.reverse(), "out of order"),
                        (lambda rows: rows[0].update(op="replace"), "don't hold|unknown")):
        copy = (days.mirror("v3") / date / "manifest.json").read_text()
        files = {p: p.read_bytes() for p in (days.mirror("v3") / date).rglob("*.parquet")}
        rewrite(days, date, "GB/gb-coh", change)
        with pytest.raises(VerifyError, match=why):
            r3.check_chain(store(days), LAST, log=quiet)
        with pytest.raises(VerifyError, match="out of order|unknown change|doesn't exist"):
            r3.rebuild(store(days), LAST, log=quiet)
        (days.mirror("v3") / date / "manifest.json").write_text(copy)
        for p, data in files.items():
            p.write_bytes(data)
    r3.check_chain(store(days), LAST, log=quiet)


def _dataset(m, name):
    return next(d for d in m["datasets"] if d["header"]["dataset"] == name)


def _rooted(edit):
    """An edit of a manifest that also recomputes its snapshot root, so only the deeper checks can find it."""
    def both(m):
        edit(m)
        m["snapshotRoot"] = snapshot_root(m["datasets"])
    return both


@pytest.mark.parametrize("edit, why", [
    (lambda m: m.update(snapshotRoot="sha256:" + "0" * 64), "isn't the root of its datasets' roots"),
    (lambda m: m["layout"].update(shards=8), "another shard count"),
    (_rooted(lambda m: _dataset(m, "DE/gleif").update(root="sha256:" + "0" * 64)), "DATASET.json|root changed"),
    (lambda m: _dataset(m, "GB/gb-coh").update(lastChanged="2027-02-03"), "DATASET.json|lastChanged"),
    (lambda m: _dataset(m, "GB/gb-coh")["documents"][1].update(sha256="sha256:0"), "SHA-256")])
def test_a_manifest_that_doesnt_follow_is_found_by_the_light_check(days, edit, why):
    days.manifest(LAST, edit)
    with pytest.raises(VerifyError, match=why):
        r3.check_chain(store(days), LAST, log=quiet)


def test_a_dataset_dropped_from_a_day_is_found(days):
    def drop(m):
        gone = _dataset(m, "GB/gleif")
        m["datasets"].remove(gone)
        m["records"] -= gone["records"]
        m["snapshotRoot"] = snapshot_root(m["datasets"])
    days.manifest(LAST, drop)
    with pytest.raises(VerifyError, match="isn't listed"):
        r3.check_chain(store(days), LAST, log=quiet)
    with pytest.raises(VerifyError, match="the manifest doesn't list the dataset"):
        r3.rebuild(store(days), LAST, log=quiet)


def test_a_missing_day_breaks_the_chain(days):
    (days.mirror("v3") / "2027-02-03" / "manifest.json").unlink()
    for check in (r3.rebuild, r3.check_chain):
        with pytest.raises(FormatError, match="is missing"):
            check(store(days), LAST, log=quiet)


def test_signatures_are_required_when_asked(days):
    assert set(r3.check_chain(store(days), LAST, log=quiet)["signatures"].values()) == {"unsigned"}
    for check in (r3.rebuild, r3.check_chain):
        with pytest.raises(VerifyError, match="no signature"):
            check(store(days), LAST, require_signature=True, log=quiet)


def test_large_files_read_in_batches_give_the_same(days, monkeypatch):
    monkeypatch.setattr(r3, "WHOLE_FILE_ROWS", 0)
    monkeypatch.setattr(r3, "BATCH_ROWS", 7)
    assert r3.rebuild(store(days), LAST, log=quiet)["ok"] and prove(days)["ok"]


def test_a_week_with_its_next_full_snapshot(tmp_path):
    """Across the weekly full snapshot: each day is right, and the new one's changes follow from the day before."""
    days = Days(tmp_path)
    for n in range(9):
        if n:
            days.world.mutate(size=0.02)
        m = days.build()
        days.publish()
    assert m["anchor"] == "2027-02-08"
    for date in ("2027-02-07", "2027-02-08", "2027-02-09"):
        assert r3.check_chain(store(days), date, log=quiet)["ok"] and prove(days, date)["ok"]
        assert r3.rebuild(store(days), date, log=quiet)["ok"]


def test_from_the_bucket_under_its_own_prefix(days, tmp_path):
    bucket = FakeBucket()
    for which, prefix in (("v2", ""), ("v3", "v3/")):
        for path in days.mirror(which).rglob("*"):
            if path.is_file():
                bucket.blob(prefix + str(path.relative_to(days.mirror(which)))).upload_from_filename(path)
    ours, theirs = BucketStore(bucket, tmp_path / "a", "v3/"), BucketStore(bucket, tmp_path / "b")
    assert r3.rebuild(ours, LAST, log=quiet)["ok"] and r3.check_chain(ours, LAST, log=quiet)["ok"]
    assert r3.prove(ours, theirs, LAST, log=quiet)["ok"]
    assert not list((tmp_path / "a" / "files").iterdir())  # files are removed after use


def test_the_command(days, capsys):
    where = ["--date", LAST, "--dir", str(days.mirror("v3"))]
    assert r3.main(where) == 0 and json.loads(capsys.readouterr().out)["mode"] == "full"
    assert r3.main([*where, "--mode", "light"]) == 0
    assert r3.main([*where, "--mode", "prove", "--v2-dir", str(days.mirror("v2"))]) == 0
    with pytest.raises(SystemExit):
        r3.main([*where, "--mode", "prove"])
    rewrite(days, FIRST, "BR/br-rfb", lambda rows: rows.pop(), which="files")
    assert r3.main(where) == 1 and "FAILED" in capsys.readouterr().err
