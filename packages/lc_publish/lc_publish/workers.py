"""One shard's share of a build, and running the shards in several processes (docs/snapshots-v2.md, "Build speed").

A record's shard comes from its directory ID, so no shard needs another: each can be read, merged, hashed and
compared with the previous state by itself. ``ShardWork`` does that for one shard and returns a ``ShardResult``, and
``results`` yields them in shard order, either made in this process or in ``processes`` worker processes. What is
made doesn't depend on which: both run the same ``ShardWork``. Everything that must happen in order (the Merkle roots,
the Parquet files, tomorrow's state) is done by the build itself, from these results, one shard after another.
"""

from __future__ import annotations

import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow as pa
from lc_core.snapshot_format import ENTITY_KIND, group_of, part_name

from .merkle import leaf
from .snapshot import ENTITY_SCHEMA, STATE_SCHEMA, StateReader, _table, entity_row, merge, sources

LEAF_BYTES = 32


def peak_mb() -> int:
    """The most memory this process has held, in MB."""
    import resource
    import sys

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on macOS, KB elsewhere
    return peak // (1 << 20 if sys.platform == "darwin" else 1 << 10)


@dataclass
class ShardResult:
    shard: int
    records: int = 0
    shared: int = 0  # records in more than one source
    per_source: Counter = field(default_factory=Counter)
    stats: dict = field(default_factory=dict)  # {name: Counter}
    leis: list = field(default_factory=list)  # [(LEI, directory ID)]
    parts: dict = field(default_factory=dict)  # {part name: (info, rows, leaves joined, the rows as a table or None)}
    changes: list = field(default_factory=list)  # the day's change rows, in ID order
    counted: Counter = field(default_factory=Counter)  # {"add" | "change" | "delete": n}
    state: object = None  # tomorrow's state of this shard, a table, or None when it has no record
    spent: Counter = field(default_factory=Counter)  # seconds per stage
    worker_peak_mb: int = 0  # the most memory its worker process has held so far
    v3: object = None  # the same shard for snapshot v3 (lc_publish.datasets.ShardDatasets), if it was asked for
    v3_error: str = None  # or why it couldn't be made


def split_leaves(joined: bytes):
    return (joined[i:i + LEAF_BYTES] for i in range(0, len(joined), LEAF_BYTES))


def diff_rows(rows, key: str, leaves, old: dict | None) -> tuple:
    """(change rows in ID order, {op: count}) of these rows against the shard's previous state ({ID: hash}, which is
    used up; None: there is none, so nothing is a change)."""
    out, counted = [], Counter()
    if old is None:
        return out, counted
    for row, h in zip(rows, leaves):
        before = old.pop(row[key], None)
        if before is None:
            out.append({"op": "add", **row})
            counted["add"] += 1
        elif before != h[:16]:
            out.append({"op": "change", **row})
            counted["change"] += 1
    for rid in old:
        out.append({"op": "delete", key: rid})
        counted["delete"] += 1
    out.sort(key=lambda r: r[key])
    return out, counted


def state_table(n: int, rows, key: str, leaves):
    return pa.table({"shard": [n] * len(rows), "id": [r[key] for r in rows], "h": [h[:16] for h in leaves]},
                    schema=STATE_SCHEMA) if rows else None


class ShardWork:
    """Builds the entities of one shard. ``state`` is the previous day's StateReader, or None. With ``tables``, each
    part's rows also come back as a table to write; a changes day publishes no parts, so it needs only their leaves.
    ``v3`` (lc_publish.shadow.ShardV3, or None) makes the same shard for snapshot v3, after v2's work and apart from
    it: whatever goes wrong there comes back as ``v3_error``, with v2's result untouched."""

    def __init__(self, layout: dict, state, tables: bool, v3=None):
        self.layout, self.state, self.tables, self.v3 = layout, state, tables, v3
        registered = sources()
        self.order, self.by_id = [s["id"] for s in registered], {s["id"]: s for s in registered}

    def __call__(self, n: int, shard: dict, with_v3: bool = True) -> ShardResult:
        out, clock = ShardResult(n), time.monotonic
        mark = clock()
        for sid, records in shard.items():
            out.per_source[sid] += len(records)
        unmapped = Counter()
        merged = merge(shard, self.order, unmapped=unmapped)
        for_v3 = self.v3.take(shard) if self.v3 and with_v3 else None
        shard.clear()  # the sources' records: free them before the rows are made (v3 keeps the few it needs)
        rows = [entity_row(merged[d], self.by_id) for d in sorted(merged)]
        del merged
        out.spent["rows_s"] += clock() - mark
        mark = clock()
        leaves = [leaf(r) for r in rows]
        out.spent["leaf_s"] += clock() - mark
        mark = clock()
        stats = {"byCountry": Counter(), "bySources": Counter(), "byStatus": Counter(), "byStatusCategory": Counter(),
                 "unmappedStatus": unmapped}
        part_rows, part_leaves, info = defaultdict(list), defaultdict(list), {}
        for row, h in zip(rows, leaves):
            if row["lei"]:
                out.leis.append((row["lei"], row["directoryId"]))
            out.shared += "," in row["sources"]
            group = group_of(row["country"], row["sources"])
            of = self.layout.get(group, 1)
            name = part_name(group, n % of, of)
            part_rows[name].append(row)
            part_leaves[name].append(h)
            if name not in info:
                info[name] = {"kind": ENTITY_KIND, "group": group, "country": row["country"],
                              "sources": row["sources"].split(","), "part": n % of, "of": of}
            stats["byCountry"][row["country"]] += 1
            stats["bySources"][row["sources"]] += 1
            stats["byStatus"][row["legalStatus"]] += 1
            stats["byStatusCategory"][row["statusCategory"]] += 1
        out.stats, out.records = stats, len(rows)
        out.parts = {name: (info[name], len(part_rows[name]), b"".join(part_leaves[name]),
                            _table(part_rows[name], ENTITY_SCHEMA) if self.tables else None) for name in sorted(part_rows)}
        out.spent["parts_s"] += clock() - mark
        mark = clock()
        old = self.state.shard(n) if self.state else None
        if for_v3:
            for_v3.before(n, old)  # the next line uses ``old`` up
        out.changes, out.counted = diff_rows(rows, "directoryId", leaves, old)
        out.state = state_table(n, rows, "directoryId", leaves)
        out.spent["diff_s"] += clock() - mark
        if for_v3:
            mark = clock()
            out.v3, out.v3_error = for_v3.build(n, self.order, self.by_id, rows, leaves)
            out.spent["v3_s"] += clock() - mark
        return out


class BucketReaders:
    """Opens the sources' stores in a bucket. A worker process can't be handed an open Cloud Storage client, so it
    gets this and opens its own."""

    def __init__(self, bucket: str, prefixes: dict):
        self.bucket, self.prefixes = bucket, dict(prefixes)

    def open(self) -> dict:
        from google.cloud import storage

        from .__main__ import shard_reader

        bucket = storage.Client().bucket(self.bucket)
        return {sid: shard_reader(bucket, prefix) for sid, prefix in self.prefixes.items()}


_worker: dict = {}  # a worker process's own readers, reading threads and ShardWork


def _start_worker(opener, layout, state_path, tables, v3):
    from concurrent.futures import ThreadPoolExecutor

    readers = opener.open()
    _worker.update(readers=readers, pool=ThreadPoolExecutor(max_workers=min(8, max(1, len(readers)))),
                   work=ShardWork(layout, StateReader(Path(state_path), one_pass=False) if state_path else None, tables, v3))


def _run_shard(n: int, with_v3: bool = False) -> ShardResult:
    mark = time.monotonic()
    shard = dict(zip(_worker["readers"], _worker["pool"].map(lambda read: read(n), _worker["readers"].values())))
    read_s = time.monotonic() - mark
    out = _worker["work"](n, shard, with_v3)
    out.spent["read_s"] += read_s
    out.worker_peak_mb = peak_mb()
    return out


def results(readers: dict, shards: int, *, layout: dict, state=None, tables: bool, depth: int = 0, processes: int = 1,
            opener=None, v3=None, v3_on=lambda: True):
    """Yield every shard's ShardResult, in shard order. With ``v3`` (lc_publish.shadow.ShardV3), each also has snapshot v3's
    shard, as long as ``v3_on()`` is true.

    With ``processes`` above 1 and an ``opener`` (an object with ``open() -> {source ID: read(n)}`` that can be sent to
    a process), worker processes read and build the shards. At most ``processes`` + 1 shards are in hand at a time,
    so memory doesn't grow with the directory's size beyond its shards'. A worker that dies fails the build."""
    if processes <= 1 or opener is None:
        from .snapshot import _read_ahead

        work = ShardWork(layout, state, tables, v3)
        shards_in = _read_ahead(readers, shards, depth)
        while True:
            mark = time.monotonic()
            got = next(shards_in, None)
            if got is None:
                return
            read_s = time.monotonic() - mark
            out = work(*got, v3_on())
            out.spent["read_s"] += read_s
            yield out
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    # spawn, never fork: a forked copy of a process with open connections and running threads isn't safe to use.
    pool = ProcessPoolExecutor(max_workers=processes, mp_context=multiprocessing.get_context("spawn"),
                               initializer=_start_worker,
                               initargs=(opener, layout, str(state.path) if state else None, tables, v3))
    try:
        queued, upcoming = deque(), iter(range(shards))
        for n in upcoming:
            queued.append(pool.submit(_run_shard, n, v3 is not None and v3_on()))
            if len(queued) > processes:
                yield queued.popleft().result()
        while queued:
            yield queued.popleft().result()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
