"""Snapshot v3 in shadow: made by the daily build beside v2, kept in its own place, read by nothing (licence-phase-2-plan.md,
step 5; config/publishing.yaml ``snapshot_v3``).

v3 uses the same pass over the shards as v2, so nothing is read or made twice: an entity that only one source has
keeps v2's very row and hash. For every other entity, each shard puts the parts back together and compares them with v2's
row, every day; one difference drops v3.

**v2 comes first, always.** v3's work on a shard comes after v2's. Any error, or too little time
(``stop_after_minutes``), drops v3 for that day: its files are deleted, an event says why (``v3-dropped``), and v2 goes on as if it
weren't there. v3 is uploaded only after v2 is published, pruned and described in DeDi. The day after a dropped day, v3
starts again with a full snapshot. The one thing this can't contain is the process running out of memory, which is why v3's full
snapshots wait for a day when v2 writes no parts.

In the snapshots bucket v3 is under ``v3/``, laid out like v2's top level (``latest.json``, ``<date>/``, ``parts/``). Its state is in
the data bucket under ``publish/state-v3/``.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

from lc_core import licence as licences
from lc_core import snapshot_v3 as v3
from lc_core import tombstone
from lc_core.snapshot_format import SHARDS

from . import datasets as ds
from .prune import Place, prune
from .snapshot import COLUMNS, RELATIONSHIP_COLUMNS
from .split import LINK_COLUMNS, differences, split
from .upload import UploadError, upload_state

PREFIX = "v3/"
STATE_PREFIX = "publish/state-v3"
PLACE = Place(PREFIX, STATE_PREFIX, v3.check_manifest,
              lambda m: (f["object"] for d in m["datasets"] for f in d["files"]), "v3-pruned")
COLUMNS_V3 = {v3.ENTITIES: COLUMNS, v3.LINKS: LINK_COLUMNS, v3.RELATIONSHIPS: RELATIONSHIP_COLUMNS}
UPLOADS_AT_ONCE = 8  # a full day has a few thousand small files


class ShadowError(Exception):
    """v3 can't go on today; the message is our own wording."""


def why(exc: Exception) -> str:
    """What went wrong, for the log: our own errors' words, and only the type of any other, whose message might quote a record."""
    ours = isinstance(exc, (ShadowError, v3.FormatError, ds.StateError, licences.LicenceError, UploadError))
    return f"{type(exc).__name__}: {exc}"[:300] if ours else type(exc).__name__


# ---- in the worker processes ----

class ShardV3:
    """What a worker needs to make v3's shards: the previous v3 state (or None), and whether the day's files are written."""

    def __init__(self, state, tables: bool):
        self.state, self.tables = state, tables

    def take(self, shard: dict) -> "_Shard":
        return _Shard(self, shard)


class _Shard:
    """One shard for v3: ``take``n before v2 merges it, ``before`` v2 uses its old state up, and ``build``t after v2 is done.
    Nothing here raises: ``build`` returns (the shard or None, why not)."""

    def __init__(self, maker: ShardV3, shard: dict):
        self.maker, self.kept, self.ids, self.old, self.error = maker, {}, set(), None, None
        try:
            seen = set()
            for records in shard.values():  # the IDs in more than one source: the others need only v2's row
                self.ids.update(seen.intersection(records))
                seen.update(records)
            for records in shard.values():
                self.ids.update(rid for rid, record in records.items() if tombstone.is_tombstone(record))
            for sid, records in shard.items():
                self.kept[sid] = {rid: records[rid] for rid in self.ids if rid in records}
        except Exception as exc:
            self.error = why(exc)

    def before(self, n: int, v2_old):
        if self.error or self.maker.state is None:
            return
        try:
            self.old = self.maker.state.shard(n, v2_old)
        except Exception as exc:
            self.error = why(exc)

    def build(self, n: int, order: list, by_id: dict, rows: list, leaves: list) -> tuple:
        if self.error:
            return None, self.error
        try:
            found = split(self.kept, order, by_id)
            wrong = differences(found, {row["directoryId"]: row for row in rows if row["directoryId"] in self.ids})
            if wrong:  # IDs and field names, never values
                raise ShadowError(f"shard {n}: {len(wrong)}{' or more' if len(wrong) >= 20 else ''} entities aren't v2's; {wrong[0]}")
            for row in rows:
                if row["directoryId"] not in self.ids:
                    found.parts.setdefault(row["sources"], {})[row["directoryId"]] = row
            return ds.shard_datasets(n, found, self.old, self.maker.tables,
                                     {id(row): h for row, h in zip(rows, leaves)}), None
        except Exception as exc:
            return None, why(exc)


# ---- in the build's own process ----

@dataclass
class Inputs:
    """What the job knows and v3 needs. ``relationship_sources``: the sources that publish relationships; ``overlay``:
    returns the admin's licence edits, or None."""
    relationship_sources: list
    overlay: object = lambda: None


def control_overlay():
    """The admin's licence edits, next to the control state (lc_core.licence.OVERLAY_NAME). None if there are none."""
    state = os.environ.get("LC_CONTROL_STATE_URI", "")
    if not state:
        return None
    uri = state.rsplit("/", 1)[0] + "/" + licences.OVERLAY_NAME
    if not uri.startswith("gs://"):
        path = Path(uri)
        return json.loads(path.read_bytes()) if path.exists() else None
    from google.api_core.exceptions import NotFound
    from google.cloud import storage

    bucket, _, name = uri.removeprefix("gs://").partition("/")
    try:
        return json.loads(storage.Client().bucket(bucket).blob(name).download_as_bytes())
    except NotFound:
        return None


def previous_day(snapshots, data, today: str, work: Path, v2_previous) -> tuple:
    """(v3's last manifest, its State, None), or (that manifest or None, None, why v3 must start again)."""
    def read(name):
        blob = snapshots.blob(PREFIX + name)
        return json.loads(blob.download_as_bytes()) if blob.exists() else None

    latest = read("latest.json")
    if latest is None:
        return None, None, None  # the first v3 day
    manifest = read(f"{latest['date']}/manifest.json")
    if manifest is not None and manifest["date"] == today:  # building today again: start from today's base
        base = manifest.get("base")
        manifest = read(f"{base['date']}/manifest.json") if base else None
    if manifest is None:
        return None, None, "the previous v3 manifest is missing"
    v3.check_manifest(manifest)
    if v2_previous is None or manifest["date"] != v2_previous["date"]:
        return manifest, None, "v3 has no state for the day before"
    if manifest["columns"] != COLUMNS_V3:
        return manifest, None, "the v3 columns changed"
    target = work / "previous-state-v3"
    target.mkdir(parents=True, exist_ok=True)
    for name in (*ds.STATE_FILES, "state.json"):
        blob = data.blob(f"{STATE_PREFIX}/{manifest['date']}/{name}")
        if blob.exists():  # State says which one is missing
            blob.download_to_filename(str(target / name))
    try:
        return manifest, ds.State(target, manifest, v2_previous["snapshotRoot"]), None
    except ds.StateError as exc:
        return manifest, None, str(exc)


class Shadow:
    """One day of v3 beside v2's build. Its methods never raise: an error drops v3 for the day."""

    def __init__(self, snapshots, data, date: str, work: Path, settings, inputs: Inputs, v2_previous, record, *,
                 started: float = None, shards: int = SHARDS, clock=time.monotonic):
        self.snapshots, self.data, self.date, self.work, self.settings = snapshots, data, date, Path(work), settings
        self.inputs, self.v2_previous, self.record, self.shards, self.clock = inputs, v2_previous, record, shards, clock
        self.started = clock() if started is None else started
        self.out, self.writer, self.state, self.previous, self.manifest = self.work / "out-v3", None, None, None, None
        self.relationships_from, self.seconds = None, 0.0

    def _guarded(self, step):
        """Run one step; whatever goes wrong drops v3."""
        mark = self.clock()
        try:
            return step()
        except Exception as exc:
            self.drop(why(exc))
        finally:
            self.seconds += self.clock() - mark

    def _say(self, event: dict):
        try:
            self.record(event)
        except Exception as exc:  # v3 never stops a build, not even by what it says
            print(json.dumps({"event": "v3-event-lost", "lost": event["event"], "error": type(exc).__name__}), flush=True)

    def drop(self, reason: str):
        writer, self.writer, self.manifest = self.writer, None, None
        try:
            if writer:
                writer.__exit__(ShadowError, None, None)
        except Exception:
            pass  # its files are deleted next, whatever state they are in
        shutil.rmtree(self.out, ignore_errors=True)  # the disk is memory on Cloud Run
        shutil.rmtree(self.work / "previous-state-v3", ignore_errors=True)
        self._say({"event": "v3-dropped", "date": self.date, "reason": reason})

    def active(self) -> bool:
        """Whether v3 is still being made; out of time, it is dropped."""
        limit = self.settings.v3.stop_after_minutes
        if (self.writer or self.manifest) and self.clock() - self.started > limit * 60:
            self.drop(f"not finished {limit} minutes after the build started")
        return self.writer is not None

    def begin(self, v2_decided: dict):
        self._guarded(lambda: self._begin(v2_decided))

    def _begin(self, v2_decided):
        sources = self.inputs.relationship_sources
        if len(sources) > 1:
            raise ShadowError("relationships from several sources: their rows don't say which one each is from")
        self.relationships_from = sources[0] if sources else None
        overlay, warnings = licences.load_overlay(self.inputs.overlay)
        records, more = licences.effective_records(overlay=overlay)
        for warning in (warnings + more)[:5]:
            self._say({"event": "v3-licence-warning", "reason": warning[:300]})
        self.previous, self.state, restart = previous_day(self.snapshots, self.data, self.date, self.work, self.v2_previous)
        decided = ds.plan(self.date, self.previous, self.settings.snapshots, v2=self.v2_previous,
                          v2_writes_parts=v2_decided["kind"] == "full", force_full=restart, shards=self.shards)
        if decided is None:
            self._say({"event": "v3-waiting", "date": self.date,
                         "reason": (f"{restart}; " if restart else "") + "v3 starts on a day when v2 writes no parts"})
            return
        if decided["base"] is None:
            self.state = None
        own = {"id": v3.OWN, "publisher": v3.OWN, "name": "Links between sources' records"}
        self.writer = ds.Writer(self.out, self.date, decided, settings=self.settings.snapshots, terms=ds.terms(records),
                                own=(own, self.settings.own_licence), previous=self.previous, shards=self.shards)

    def work_for_shards(self):
        return ShardV3(self.state, self.writer.full) if self.writer else None

    def add(self, shard):
        """One shard's result (lc_publish.workers.ShardResult), in order."""
        if not self.active():
            return
        if shard.v3 is None:
            self.drop(shard.v3_error or f"shard {shard.shard} came without v3")
            return
        self._guarded(lambda: self.writer.add(shard.v3))
        shard.v3 = None

    def add_relationships(self, n: int, rows: list, leaves: list, old):
        """A shard of v2's relationship rows; ``old``, v2's previous state of it, isn't used up."""
        if not self.active():
            return

        def step():
            source = self.relationships_from or next(
                (d["header"]["source"]["id"] for d in (self.previous or {}).get("datasets", [])
                 if d["header"]["kind"] == v3.RELATIONSHIPS), None)  # all of yesterday's were deleted
            if source is None:
                if rows or old:
                    raise ShadowError("relationships with no source")
                return
            self.writer.add_relationships(n, source, rows, leaves, dict(old or {}) if self.state else None)
        self._guarded(step)

    def v2_writes_parts_after_all(self):
        """v2 found too many changes and is building the day again with its parts: there may be no room for v3's too."""
        if self.writer and self.writer.full:
            self.drop("v2 writes its parts today too")

    def finish(self, v2_manifest: dict):
        """Close v3's day and check it against v2's."""
        if not self.active():
            return

        def step():
            m = self.writer.finish(v2_manifest["snapshotRoot"])
            for name, ours, theirs in (("records", m["records"], v2_manifest["records"]),
                                       ("relationships", m["relationships"], v2_manifest["relationships"]),
                                       ("records in several sources", m["linked"]["records"], v2_manifest["inMoreThanOneSource"])):
                if ours != theirs:
                    raise ShadowError(f"{ours} {name}; v2 has {theirs}")
            self.writer.__exit__(None, None, None)
            self.writer, self.manifest = None, m
        self._guarded(step)
        shutil.rmtree(self.work / "previous-state-v3", ignore_errors=True)

    def publish(self, now=None):
        """Upload the day, point v3/latest.json at it, then prune v3's old days. After all of v2's work."""
        self.active()  # out of time: dropped here
        if self.manifest is None:
            return None
        m, mark = self.manifest, self.clock()
        sent = self._guarded(lambda: self._upload(m))
        if sent is None:
            return None
        changes = [d["changes"] for d in m["datasets"]]
        self._say({"event": "v3-built", "ok": True, "base": (m["base"] or {}).get("date"),
                     **{k: m[k] for k in ("date", "kind", "why", "anchor", "records", "relationships", "linked", "snapshotRoot")},
                     "datasets": len(m["datasets"]), "parts": sum(len(d["files"]) for d in m["datasets"]),
                     **{k: sum(c[k] for c in changes) for k in ("added", "changed", "deleted")}, **sent,
                     "upload_s": round(self.clock() - mark), "seconds": round(self.seconds)})
        try:  # while it is a shadow, no month's first snapshot is kept for good
            settings = replace(self.settings.snapshots, keep_monthly_full=False)
            prune(self.snapshots, self.data, self.date, {"date": self.date}, settings, now=now, log=self._say, place=PLACE)
        except Exception as exc:  # the next run tries again
            self._say({"event": "v3-prune-skipped", "reason": why(exc)})
        return m

    def _upload(self, m: dict) -> dict:
        from google.api_core.exceptions import PreconditionFailed

        bucket, out, day = self.snapshots, self.out, f"{PREFIX}{self.date}/"

        def store(f):  # a part, stored once by its content
            existing = bucket.get_blob(PREFIX + f["object"])
            if existing is None:
                try:
                    bucket.blob(PREFIX + f["object"]).upload_from_filename(str(out / "parts" / f["name"]), if_generation_match=0)
                    return f["bytes"]
                except PreconditionFailed:
                    return None
            if existing.size != f["bytes"]:
                raise UploadError(f"{f['object']} is stored with another size")
            return None

        def send(f):
            bucket.blob(PREFIX + f["object"]).upload_from_filename(str(out / "day" / f["name"]))
            return f["bytes"]

        parts = [f for d in m["datasets"] for f in d["files"] if "object" in f]
        daily = [f for d in m["datasets"] for f in d["changes"]["files"] + d["documents"] if f["object"].startswith(self.date)]
        with ThreadPoolExecutor(max_workers=UPLOADS_AT_ONCE) as pool:  # as in v2: what a manifest names goes before it
            stored = list(pool.map(store, parts))
            sent = list(pool.map(send, daily))
        bucket.blob(f"{day}NOTICE.txt").upload_from_filename(str(out / "NOTICE.txt"))
        bucket.blob(f"{day}manifest.json").upload_from_filename(str(out / "manifest.json"), content_type="application/json")
        keep = {PREFIX + f["object"] for f in daily} | {f"{day}NOTICE.txt", f"{day}manifest.json"}
        for blob in bucket.list_blobs(prefix=day):  # the same day built again: what its manifest no longer names
            if blob.name not in keep:
                blob.delete()
        upload_state(self.data, out, self.date, STATE_PREFIX)
        pointer = {"schemaVersion": v3.SCHEMA_VERSION, "prefix": self.date, "manifest": f"{self.date}/manifest.json",
                   **{k: m[k] for k in ("date", "kind", "anchor", "snapshotRoot")}}
        bucket.blob(f"{PREFIX}latest.json").upload_from_string(json.dumps(pointer, indent=2), content_type="application/json")
        new = [b for b in stored if b is not None]
        return {"uploaded": len(new) + len(sent), "reused": len(stored) - len(new), "bytes": sum(new) + sum(sent)}

