"""The build's worker processes (lc_publish.workers): the same days, byte for byte, as one process builds, and a day
with changes only writes no parts."""

from dataclasses import replace

import pytest
from lc_core.publishing import load
from lc_publish.snapshot import STATE_FILES, StateReader, build_sharded
from lc_publish.testing import MemoryReaders, World


def settings(**over):
    return replace(load().snapshots, **{"full_every_days": 3, "part_target_records": 400, "change_file_max_rows": 50,
                                        "full_when_changes_exceed": 0.25, **over})


def files(out):
    return {str(p.relative_to(out)): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()}


def build(world, out, date, previous=None, before=None, processes=1, timings=None, **over):
    """A day built from the world as it is now, against the day built in ``before``."""
    state = {kind: StateReader(before / "state" / name) for kind, name in STATE_FILES.items()} if previous else None
    opener = MemoryReaders(world.sources) if processes > 1 else None
    return build_sharded(world.readers(), out, date, settings=settings(build_processes=processes, **over),
                         previous=previous, state=state, relationships=world.relationship_reader(), opener=opener,
                         timings=timings)


def test_worker_processes_build_the_same_bytes(tmp_path):
    """A full day, a changes day and a day that becomes full by its changes, in one process and in three."""
    world, one, last, kinds = World(n=500), None, None, []
    for day, size in (("2026-11-18", None), ("2026-11-19", 0.02), ("2026-11-20", 0.5)):
        if size:
            world.mutate(size)
        previous, before = one, tmp_path / f"one-{last}"
        one = build(world, tmp_path / f"one-{day}", day, previous, before)
        timings = {}
        many = build(world, tmp_path / f"many-{day}", day, previous, before, processes=3, timings=timings)
        assert one == many
        assert timings["worker_peak_mb"] > 0 and timings["peak_mb"] > 0
        assert files(tmp_path / f"one-{day}") == files(tmp_path / f"many-{day}")
        kinds.append(one["kind"])
        last = day
    assert kinds == ["full", "changes", "full"]


def test_a_changes_day_writes_no_parts_but_names_their_roots(tmp_path):
    world = World(n=200)
    first = build(world, tmp_path / "a", "2026-11-18")
    world.mutate()
    second = build(world, tmp_path / "b", "2026-11-19", first, tmp_path / "a")
    assert second["kind"] == "changes" and not list((tmp_path / "b" / "parts").iterdir())
    forced = build(world, tmp_path / "c", "2026-11-19", first, tmp_path / "a", full_every_days=1)  # the same records, in full
    assert forced["kind"] == "full" and list((tmp_path / "c" / "parts").iterdir())
    assert forced["snapshotRoot"] == second["snapshotRoot"]
    assert {p["name"]: p["root"] for p in forced["parts"]} == {p["name"]: p["root"] for p in second["parts"]}


def test_too_many_changes_build_the_day_again_in_full_with_its_changes(tmp_path):
    world = World(n=200)
    first = build(world, tmp_path / "a", "2026-11-18")
    world.mutate(0.6)
    m = build(world, tmp_path / "b", "2026-11-19", first, tmp_path / "a")
    assert m["kind"] == "full" and "changes exceed" in m["why"] and m["base"]["date"] == "2026-11-18"
    assert m["changes"]["changed"] and m["records"] == sum(p["records"] for p in m["parts"] if p["kind"] == "entities")
    assert all((tmp_path / "b" / "parts" / p["name"]).exists() for p in m["parts"])  # counted once, not twice


def test_a_worker_that_cant_read_fails_the_build(tmp_path):
    world = World(n=50)
    with pytest.raises(OSError, match="shard 5 can't be read"):
        build_sharded(world.readers(), tmp_path / "a", "2026-11-18", settings=settings(build_processes=2),
                      opener=MemoryReaders(world.sources, fail_shard=5))


def test_the_job_gives_the_workers_the_bucket_and_each_sources_store():
    from lc_publish.workers import BucketReaders
    import pickle

    sent = pickle.loads(pickle.dumps(BucketReaders("a-bucket", {"gleif": "gleif", "gb-coh": "gb"})))
    assert (sent.bucket, sent.prefixes) == ("a-bucket", {"gleif": "gleif", "gb-coh": "gb"})
