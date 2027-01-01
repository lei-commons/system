"""Snapshot v3 in shadow (lc_publish.shadow), through the real job steps into in-memory buckets: v3's days are published,
rebuilt and proven against v2's; and whatever goes wrong in v3, v2's day is byte for byte what it is without v3."""

import json
from dataclasses import replace
from datetime import date as Date
from datetime import datetime, timedelta, timezone

import pytest
from lc_core import licence, tombstone
from lc_core.publishing import V3Settings, load
from lc_core.sources import merge_order
from lc_publish import datasets as ds
from lc_publish import rebuild_v3, shadow
from lc_publish.job import publish
from lc_publish.rebuild import BucketStore
from lc_publish.testing import FakeBucket, MemoryReaders, World, did

START = Date(2026, 11, 18)
SHARDS = 16  # production has 256; the steps are the same


def settings(mode="shadow", stop=120, **over):
    base = load()
    snaps = replace(base.snapshots, **{"full_every_days": 3, "retain_days": 30, "part_target_records": 400,
                                       "change_file_max_rows": 50, "full_when_changes_exceed": 0.25, "state_kept": 3,
                                       "prune_grace_days": 0, "prune_dry_run": False, **over})
    return replace(base, snapshots=snaps, v3=V3Settings(mode, stop))


class Env:
    """The same made-up directory published day after day, by the job's own steps."""

    def __init__(self, tmp_path, name="run", s=None, inputs=None, processes=1, n=120):
        self.tmp, self.settings, self.processes = tmp_path / name, s or settings(), processes
        self.inputs = inputs or shadow.Inputs(["gleif"])
        self.now = datetime(2026, 11, 18, 3, tzinfo=timezone.utc)
        self.snapshots, self.data = FakeBucket(lambda: self.now), FakeBucket(lambda: self.now)
        self.world, self.events, self.days, self.runs = World(n=n), [], 0, 0
        self.world.sources["gb-coh"][did(1)] = tombstone.make(self.world.sources["gb-coh"][did(1)], did(2))

    def date(self, day=None):
        return (START + timedelta(days=self.days - 1 if day is None else day)).isoformat()

    def publish(self, change=0.02, again=False):
        """The next day after ``change`` of the directory, or the same day ``again``."""
        if not again:
            self.days += 1
        if change and self.days > 1:
            self.world.mutate(change)
        self.runs += 1
        self.now = datetime.fromisoformat(self.date() + "T03:00:00+00:00") + timedelta(minutes=self.runs)
        work = self.tmp / f"work-{self.runs}"
        work.mkdir(parents=True)
        s = replace(self.settings, snapshots=replace(self.settings.snapshots, build_processes=self.processes))
        before = len(self.events)
        m = publish(self.snapshots, self.data, self.date(), self.world.readers(SHARDS), self.world.relationship_reader(SHARDS), s, work,
                    self.events.append, now=self.now, v3=self.inputs, shards=SHARDS,
                    opener=MemoryReaders(self.world.sources, shards=SHARDS) if self.processes > 1 else None)
        self.last, self.work = self.events[before:], work
        return m

    def event(self, name):
        return next((e for e in self.last if e["event"] == name), None)

    def v2_objects(self):
        """Everything v2 published, in both buckets."""
        return ({k: v["data"] for k, v in self.snapshots.objects.items() if not k.startswith("v3/")},
                {k: v["data"] for k, v in self.data.objects.items() if not k.startswith("publish/state-v3/")})

    def v3_objects(self):
        return [k for k in self.snapshots.objects if k.startswith("v3/")], [k for k in self.data.objects if "state-v3" in k]

    def check(self, date=None):
        """Rebuild v3's day in full, and prove it against v2's."""
        date, self.runs = date or self.date(), self.runs + 1
        store = lambda n, prefix="": BucketStore(self.snapshots, self.tmp / f"read-{self.runs}-{n}", prefix)  # noqa: E731
        quiet = lambda r: None  # noqa: E731
        assert rebuild_v3.rebuild(store(1, "v3/"), date, log=quiet)["ok"]
        return rebuild_v3.prove(store(2, "v3/"), store(3), date, log=quiet)


# ---- v3's days ----

def test_v3_is_published_beside_v2_and_rebuilds_to_the_same_records(tmp_path):
    env, kinds = Env(tmp_path), []
    for _ in range(9):
        m = env.publish()
        built = env.event("v3-built")
        kinds.append((m["kind"], built and built["kind"]))
        assert not env.event("v3-dropped")
        if built:
            assert env.check()["ok"]
            assert built["records"] == m["records"] and built["relationships"] == m["relationships"]
            assert built["linked"]["records"] == m["inMoreThanOneSource"]
        assert not (env.work / "previous-state-v3").exists()
    # v3 never writes its files on a day v2 writes its own: it starts on the second day, and its full days follow v2's.
    assert kinds == [("full", None), ("changes", "full"), ("changes", "changes"), ("full", "changes"), ("changes", "full"),
                     ("changes", "changes"), ("full", "changes"), ("changes", "full"), ("changes", "changes")]
    assert [e["event"] for e in env.events if e["event"].startswith("v3-")][:2] == ["v3-waiting", "v3-built"]
    for date in ("2026-11-20", "2026-11-23"):  # an earlier day of the chain, too
        assert env.check(date)["ok"]


def test_v2_is_the_same_with_v3_on_and_off_in_one_process_and_in_three(tmp_path):
    runs = [Env(tmp_path, "off", settings("off")), Env(tmp_path, "on"), Env(tmp_path, "on-3", processes=3)]
    for day in range(4):
        made = [env.publish() for env in runs]
        assert made[0] == made[1] == made[2]
        assert runs[0].v2_objects() == runs[1].v2_objects() == runs[2].v2_objects()
        assert runs[0].v3_objects() == ([], []) and not any(e["event"].startswith("v3-") for e in runs[0].events)
        assert {k: runs[1].snapshots.objects[k]["data"] for k in runs[1].v3_objects()[0]} == \
               {k: runs[2].snapshots.objects[k]["data"] for k in runs[2].v3_objects()[0]}  # v3's bytes don't depend on it either
    assert runs[2].event("timings")["v3_s"] >= 0 and "v3_publish_s" in runs[2].event("timings")
    assert runs[2].check()["ok"]


def test_the_first_days_files_are_uploaded_before_anything_points_at_them(tmp_path):
    env = Env(tmp_path)
    env.publish()
    before = len(env.snapshots.writes)
    env.publish()
    writes = env.snapshots.writes[before:]
    first_v3 = next(i for i, w in enumerate(writes) if w.startswith("v3/"))
    assert writes.index("latest.json") < first_v3 and not any(w.startswith("v3/") for w in writes[:first_v3])
    assert all(w.startswith("v3/") for w in writes[first_v3:])  # v2 is done before v3 begins
    day = f"v3/{env.date()}"
    assert writes[-3:] == [f"{day}/NOTICE.txt", f"{day}/manifest.json", "v3/latest.json"]
    assert json.loads(env.snapshots.objects["v3/latest.json"]["data"])["date"] == env.date()
    assert env.data.writes[-1] == f"publish/state-v3/{env.date()}/state.json"


def test_the_same_day_built_again_replaces_it(tmp_path):
    env = Env(tmp_path)
    for _ in range(3):
        env.publish()
    first = env.event("v3-built")
    env.publish(change=0.03, again=True)
    second = env.event("v3-built")
    assert (first["kind"], second["kind"], second["base"]) == ("changes", "changes", first["base"])
    assert first["snapshotRoot"] != second["snapshotRoot"] and env.check()["ok"]
    m = json.loads(env.snapshots.objects[f"v3/{env.date()}/manifest.json"]["data"])
    named = {f["object"] for d in m["datasets"] for f in d["changes"]["files"] + d["documents"]}
    stored = {k.removeprefix("v3/") for k in env.v3_objects()[0] if k.startswith(f"v3/{env.date()}/")}
    assert stored == {n for n in named if n.startswith(env.date())} | {f"{env.date()}/NOTICE.txt", f"{env.date()}/manifest.json"}
    env.publish()
    assert env.event("v3-built")["base"] == env.date(2) and env.check()["ok"]


# ---- failures ----

class Broken(Exception):
    pass


def breaks(*_, **__):
    raise Broken("LECOZZ000000000001XX GB CO 1 LIMITED")  # as a library's message might quote a record


FAILURES = {
    "deciding the day": (shadow.ds, "plan"),
    "the licences": (shadow.licences, "effective_records"),
    "the previous state": (shadow, "previous_day"),
    "opening the files": (shadow.ds.Writer, "__init__"),
    "taking a shard": (shadow.tombstone, "is_tombstone"),
    "the old state of a shard": (shadow.ds.State, "shard"),
    "splitting": (shadow, "split"),
    "a shard's datasets": (shadow.ds, "shard_datasets"),
    "writing a shard": (shadow.ds.Writer, "add"),
    "the relationships": (shadow.ds.Writer, "add_relationships"),
    "finishing": (shadow.ds.Writer, "finish"),
    "closing": (shadow.ds.Writer, "__exit__"),
    "uploading": (shadow.Shadow, "_upload"),
    "uploading the state": (shadow, "upload_state"),
}


@pytest.mark.parametrize("what", FAILURES)
@pytest.mark.parametrize("day", [2, 3], ids=["a full v3 day", "a changes day"])
def test_a_failure_in_v3_drops_v3_and_leaves_v2_as_it_is(tmp_path, monkeypatch, what, day):
    if (what, day) == ("the old state of a shard", 2):
        pytest.skip("the first v3 day has no previous state")
    plain, env = Env(tmp_path, "plain", settings("off")), Env(tmp_path, "broken")
    for _ in range(day - 1):
        plain.publish(), env.publish()
    pointer = env.snapshots.objects.get("v3/latest.json")
    where, name = FAILURES[what]
    with monkeypatch.context() as patch:
        if what == "taking a shard":  # v2 uses the same function: break it for v3 only
            patch.setattr(shadow, "tombstone", type("Gone", (), {"is_tombstone": staticmethod(breaks)}))
        else:
            patch.setattr(where, name, breaks)
        assert plain.publish() == env.publish()
    assert plain.v2_objects() == env.v2_objects()
    dropped = [e for e in env.last if e["event"] == "v3-dropped"]
    assert [e["reason"] for e in dropped] == ["Broken"]  # once, and never what another library's message says
    assert not env.event("v3-built") and not env.event("failed")
    assert env.snapshots.objects.get("v3/latest.json") is pointer  # still the last good day
    assert not (env.work / "out-v3").exists() and not (env.work / "previous-state-v3").exists()
    plain.publish(), env.publish()  # the next day it starts again, in full, unless v2 writes its files
    assert plain.v2_objects() == env.v2_objects()
    built = env.event("v3-built") or (plain.publish(), env.publish(), env.event("v3-built"))[-1]
    assert built["kind"] == "full" and env.check()["ok"]


def test_a_failure_in_a_worker_process_drops_v3_only(tmp_path):
    env = Env(tmp_path, processes=2)
    env.publish(), env.publish()
    broken = env.data.objects[f"publish/state-v3/{env.date()}/several.parquet"]["data"]
    plain = Env(tmp_path, "plain", settings("off"))
    plain.publish(), plain.publish()
    env.inputs = shadow.Inputs(["gleif"])
    # Index and hashes agree with state.json, so only a worker finds that the state is another shard layout's.
    state = json.loads(env.data.objects[f"publish/state-v3/{env.date()}/state.json"]["data"])
    empty = tmp_path / "empty.parquet"
    ds.pq.write_table(ds.SEVERAL_SCHEMA.empty_table(), empty)
    state["files"]["several.parquet"] = ds.sha256_file(empty)
    env.data.blob(f"publish/state-v3/{env.date()}/several.parquet").upload_from_filename(empty)
    env.data.blob(f"publish/state-v3/{env.date()}/state.json").upload_from_string(json.dumps(state))
    assert broken != empty.read_bytes()
    assert env.publish() == plain.publish() and env.v2_objects() == plain.v2_objects()
    assert "don't name the same entities" in env.event("v3-dropped")["reason"]


def test_a_difference_from_v2_drops_v3(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.publish()
    real = shadow.split

    def wrong(*args, **kwargs):
        found = real(*args, **kwargs)
        for rid in found.links:
            for rows in found.parts.values():
                if rid in rows:
                    rows[rid] = {**rows[rid], "legalName": "SECRET VALUE"}
        return found

    monkeypatch.setattr(shadow, "split", wrong)
    env.publish()
    reason = env.event("v3-dropped")["reason"]
    assert "aren't v2's" in reason and "legalName" in reason and "SECRET" not in reason


def test_an_event_that_cant_be_recorded_doesnt_stop_v2(tmp_path, monkeypatch):
    plain, env = Env(tmp_path, "plain", settings("off")), Env(tmp_path, "mute")
    plain.publish(), env.publish()

    class Events(list):
        def append(self, event):
            if event["event"].startswith("v3-"):
                raise Broken("the log is down")
            super().append(event)

    env.events = Events(env.events)
    assert plain.publish() == env.publish() and plain.v2_objects() == env.v2_objects() and env.v3_objects()[0]
    with monkeypatch.context() as patch:
        patch.setattr(shadow, "split", breaks)  # dropped, and not even that can be said
        assert plain.publish() == env.publish() and plain.v2_objects() == env.v2_objects()


def test_out_of_time_v3_is_dropped_wherever_it_is(tmp_path, monkeypatch):
    plain, env = Env(tmp_path, "plain", settings("off")), Env(tmp_path, "slow")
    plain.publish(), env.publish()
    real, late = shadow.Shadow.finish, [0]

    def finish(self, manifest):
        real(self, manifest)
        self.started -= late[0]

    monkeypatch.setattr(shadow.Shadow, "finish", finish)
    late[0] = 120 * 60 + 1  # time runs out between finishing and uploading
    assert plain.publish() == env.publish()
    assert env.event("v3-dropped")["reason"] == "not finished 120 minutes after the build started"
    assert env.v3_objects() == ([], []) and plain.v2_objects() == env.v2_objects()
    late[0] = 0
    real_begin = shadow.Shadow.begin

    def begin(self, decided):
        real_begin(self, decided)
        self.started -= 120 * 60 + 1  # or before the first shard is done

    monkeypatch.setattr(shadow.Shadow, "begin", begin)
    assert plain.publish() == env.publish()
    assert env.event("v3-dropped") and env.v3_objects() == ([], []) and plain.v2_objects() == env.v2_objects()


def test_v2_built_twice_drops_a_full_v3_and_keeps_a_changes_one(tmp_path):
    """v2 finds too many changes for a changes day, and builds it again with its files."""
    env = Env(tmp_path)
    env.publish()
    m = env.publish(change=0.6)
    assert m["kind"] == "full" and env.event("v3-dropped")["reason"] == "v2 writes its parts today too"
    env = Env(tmp_path, "later")
    env.publish(), env.publish()
    m = env.publish(change=0.6)
    assert m["kind"] == "full" and env.event("v3-built")["kind"] == "changes" and env.check()["ok"]


def test_v3_starts_again_when_its_last_day_isnt_v2s_day_before(tmp_path):
    env = Env(tmp_path, s=settings(full_every_days=30))
    for _ in range(3):
        env.publish()
    env.settings = settings("off", full_every_days=30)
    env.publish()
    env.settings = settings(full_every_days=30)
    env.publish()
    built = env.event("v3-built")
    assert (built["kind"], built["why"], built["base"]) == ("full", "v3 has no state for the day before", None)
    assert env.check()["ok"]


def test_relationships_from_two_sources_drop_v3(tmp_path):
    env = Env(tmp_path, inputs=shadow.Inputs(["gleif", "gb-coh"]))
    env.publish()
    assert "several sources" in env.event("v3-dropped")["reason"]


def test_relationships_that_stop_coming_are_deleted(tmp_path):
    env = Env(tmp_path, s=settings(full_every_days=30))
    env.publish(), env.publish()
    had = env.event("v3-built")["relationships"]
    env.world.relationship_reader = lambda shards: None
    env.inputs = shadow.Inputs([])
    env.days += 1
    env.publish(change=0, again=True)
    built = env.event("v3-built")
    assert had and built["relationships"] == 0 and built["deleted"] == had and env.check()["ok"]
    env.publish(change=0)
    assert env.event("v3-built")["deleted"] == 0 and env.check()["ok"]


# ---- licences ----

def test_the_admins_licence_edits_reach_the_headers_and_a_broken_file_only_warns(tmp_path):
    registry = {p["records_as"]: p["id"] for p in merge_order()}
    edited = {"sources": {registry["gb-coh"]: {"fields": {"attribution_text": "As the admin wrote it"}}}}
    env = Env(tmp_path, inputs=shadow.Inputs(["gleif"], lambda: edited), s=settings(full_every_days=30))
    env.publish(), env.publish()
    day = f"v3/{env.date()}/"
    assert b"As the admin wrote it" in env.snapshots.objects[day + "GB/gb-coh/LICENSE.txt"]["data"]
    assert b"As the admin wrote it" in env.snapshots.objects[day + "NOTICE.txt"]["data"]
    assert b"As the admin" not in env.snapshots.objects[day + "GB/gleif/LICENSE.txt"]["data"]
    env.inputs = shadow.Inputs(["gleif"], breaks)
    env.publish()
    assert "unreadable (Broken)" in env.event("v3-licence-warning")["reason"] and env.event("v3-built") and env.check()["ok"]


def test_the_overlay_is_read_from_beside_the_control_state(tmp_path, monkeypatch):
    monkeypatch.delenv("LC_CONTROL_STATE_URI", raising=False)
    assert shadow.control_overlay() is None
    monkeypatch.setenv("LC_CONTROL_STATE_URI", str(tmp_path / "state.json"))
    assert shadow.control_overlay() is None
    (tmp_path / licence.OVERLAY_NAME).write_text('{"sources": {}}')
    assert shadow.control_overlay() == {"sources": {}}


# ---- pruning ----

def test_old_v3_days_are_pruned_by_v2s_rules_and_what_is_kept_still_rebuilds(tmp_path):
    env = Env(tmp_path, s=settings(retain_days=4), n=40)
    for _ in range(14):
        env.publish()
    pruned = env.event("v3-pruned")
    days = sorted({k.split("/")[1] for k in env.v3_objects()[0] if k.split("/")[1][:4] == "2026"})
    assert pruned["days_kept"] == len(days) and env.date(1) not in days and env.date(13) in days
    assert len({k.split("/")[2] for k in env.v3_objects()[1]}) == 3  # state_kept
    assert any(k.startswith("v3/parts/") for k in env.snapshots.deletes)
    for date in days:  # v3's chains may reach back to a day that v2 no longer keeps
        store = BucketStore(env.snapshots, tmp_path / f"kept-{date}", "v3/")
        assert rebuild_v3.rebuild(store, date, log=lambda r: None)["ok"]


def test_a_failed_prune_is_only_reported(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.publish()
    monkeypatch.setattr(shadow, "prune", breaks)
    env.publish()
    assert env.event("v3-built") and env.event("v3-prune-skipped")["reason"] == "Broken" and not env.event("v3-dropped")


def test_v2s_pruning_and_dedi_leave_v3_alone(tmp_path):
    from lc_publish.prune import _days

    env = Env(tmp_path)
    env.publish(), env.publish()
    assert _days(env.snapshots) == [env.date(0), env.date(1)] and _days(env.snapshots, "v3/") == [env.date(1)]
    assert not any(k.startswith("v3/") for k in env.snapshots.deletes)

