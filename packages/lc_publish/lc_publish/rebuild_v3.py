"""Rebuild and check a day of snapshot v3 from its published files, and prove it against v2 (licence-phase-2-plan.md, step 4).

    python -m lc_publish.rebuild_v3 --date 2027-02-10 --dir ./v3 [--dataset GB/gb-coh] [--out DIR] [--require-signature]
    python -m lc_publish.rebuild_v3 --date 2027-02-10 --dir ./v3 --mode light
    python -m lc_publish.rebuild_v3 --date 2027-02-10 --dir ./v3 --mode prove --v2-dir ./v2

``--bucket`` with ``--prefix`` reads the bucket instead. Nothing in the daily cycle or the nightly verify runs this yet.

- **full** (``rebuild``): one dataset at a time, its files from the full snapshot plus each day's changes, in order. Every
  file is checked against its SHA-256, and carries the dataset's own header; every row belongs to its dataset; and the
  counts and roots must be the manifest's. Since no dataset needs another, memory doesn't grow with the number of datasets, and
  ``--dataset`` checks only the ones named.
- **light** (``check_chain``): every day's manifest, signature, change files and licence files, and that each day's counts
  follow from the day before's. It doesn't read the full snapshot's files.
- **prove** (``prove``): puts every entity's parts back together by lei-commons's links and compares the result with v2's
  row, both from their published files alone. One difference fails it.
"""

from __future__ import annotations

import argparse
import heapq
import json
import shutil
import sys
import tempfile
from collections import Counter
from itertools import groupby
from pathlib import Path

import pyarrow.parquet as pq
from lc_core import snapshot_v3 as v3
from lc_core.snapshot_format import (ENTITY_KIND, RELATIONSHIP_KIND, SHARDS, FormatError, from_anchor)

from . import rebuild as v2
from .datasets import OPS, SCHEMAS, _File, dataset_json, snapshot_root
from .merkle import StreamingRoot, leaf
from .rebuild import BucketStore, DirStore, VerifyError, apply_changes, check_signature
from .snapshot import _table, sha256_file
from .split import join

# ``prove`` has every dataset open at once. A file this small is read whole, as a compact table, and closed; larger ones
# stay open and are read a few rows at a time. So a thousand datasets are neither a thousand open files nor much memory.
# (v2's reader, which ``prove`` also uses, keeps every v2 part open, as in the nightly verify.)
WHOLE_FILE_ROWS = 5_000
BATCH_ROWS = 1_000
WRITE_ROWS = 20_000
MAX_DIFFERENCES = 20


def _fail(date, name, why):
    raise VerifyError(f"{date}, {name}: {why}")


def chain_of(store, date: str) -> list:
    """[the full snapshot ``date`` starts from, ..., ``date``], each manifest checked."""
    manifest = store.read_manifest(date)
    if manifest is None:
        raise VerifyError(f"no v3 manifest for {date}")
    chain = from_anchor(store.read_manifest, manifest, check=v3.check_manifest)
    for m in chain:
        _check_roots(m)
        if _shards(m) != _shards(chain[0]):
            raise VerifyError(f"{m['date']} uses another shard count than its full snapshot")
    return chain


def _shards(m: dict) -> int:
    return (m.get("layout") or {}).get("shards", SHARDS)


def _check_roots(m: dict):
    if snapshot_root(m["datasets"]) != m["snapshotRoot"]:
        raise VerifyError(f"{m['date']}: the snapshot root isn't the root of its datasets' roots")


def _entries(m: dict) -> dict:
    return {d["header"]["dataset"]: d for d in m["datasets"]}


def _rows(store, date: str, header: dict, f: dict):
    """A file's rows, after checking its SHA-256, its number of rows and that it carries its dataset's header."""
    path = store.fetch(f["object"], f"{date}/{f['name']}")
    try:
        if sha256_file(path) != f["sha256"]:
            _fail(date, f["name"], "the file doesn't match its SHA-256")
        with pq.ParquetFile(path) as file:
            try:
                found = v3.read_metadata(file.schema_arrow.metadata)
            except (FormatError, ValueError) as exc:
                raise VerifyError(f"{date}, {f['name']}: {exc}") from exc
            if found != header:
                _fail(date, f["name"], "the file's own header isn't its dataset's")
            if file.metadata.num_rows != f["records"]:
                _fail(date, f["name"], f"{file.metadata.num_rows} rows; the manifest says {f['records']}")
            whole = file.read() if f["records"] <= WHOLE_FILE_ROWS else None
            if whole is None:
                for batch in file.iter_batches(batch_size=BATCH_ROWS):
                    yield from batch.to_pylist()
    finally:
        store.done(path)
    if whole is not None:
        for batch in whole.to_batches(max_chunksize=BATCH_ROWS):
            yield from batch.to_pylist()


def _keyed(rows, date: str, header: dict, shards: int):
    """((shard, ID), row) for each row, in order, each belonging to the dataset."""
    kind, name = header["kind"], header["dataset"]
    key, last = SCHEMAS[kind][0], None
    for k, row in v2._keyed(rows, key, shards):
        if last is not None and k <= last:
            _fail(date, name, f"rows out of order at {k[1]}")
        last = k
        if row.get("op") != "delete":
            if kind != v3.RELATIONSHIPS and row["country"] != header["country"]:
                _fail(date, name, f"{k[1]} is in {row['country']}")
            if kind == v3.ENTITIES and row["sources"] != header["source"]["id"]:
                _fail(date, name, f"{k[1]} is from {row['sources']}")
        yield k, row


def _changes(store, m: dict, entry: dict):
    """A day's change rows of one dataset, in order."""
    rows = (r for f in entry["changes"]["files"] for r in _rows(store, m["date"], entry["header"], f))
    return _keyed(rows, m["date"], entry["header"], _shards(m))


def dataset_stream(store, chain: list, name: str):
    """((shard, ID), row) of one dataset as it is on the chain's last day, in order."""
    anchor = chain[0]
    entry = _entries(anchor).get(name)
    files = entry["files"] if entry else []
    # Each file holds whole shards, in order, so the files are merged into one order.
    stream = heapq.merge(*(_keyed(_rows(store, anchor["date"], entry["header"], f), anchor["date"], entry["header"],
                                  _shards(anchor)) for f in files), key=lambda kr: kr[0])
    for m in chain[1:]:
        today = _entries(m).get(name)
        if today and today["changes"]["files"]:
            stream = apply_changes(stream, _changes(store, m, today), SCHEMAS[today["header"]["kind"]][0])
    return stream


class _Roots:
    """Recomputes a dataset's roots and its files' as lc_publish.datasets describes them, a row at a time."""

    def __init__(self, of: int):
        self.of, self.shard, self.rows = of, None, None
        self.whole, self.records, self.parts, self.counts = StreamingRoot(), 0, {}, Counter()

    def add(self, shard: int, row: dict):
        if shard != self.shard:
            self._close()
            self.shard, self.rows = shard, StreamingRoot()
        self.rows.add(leaf(row))
        self.records += 1
        self.counts[shard % self.of] += 1

    def _close(self):
        if self.rows is not None:
            node = leaf({"shard": self.shard, "root": self.rows.hexdigest()})
            self.parts.setdefault(self.shard % self.of, StreamingRoot()).add(node)
            self.whole.add(node)
            self.rows = None

    def found(self, name: str) -> tuple:
        """(records, root, [(file name, records, root)])"""
        self._close()
        return self.records, self.whole.hexdigest(), [
            (v3.file_name(name, part, self.of), self.counts[part], self.parts[part].hexdigest()) for part in sorted(self.parts)]


class _Out:
    """Writes the rebuilt files of one dataset, if asked to."""

    def __init__(self, out, header: dict, of: int):
        self.out, self.header, self.of, self.files, self.held, self.part = out, header, of, {}, [], None
        self.schema = SCHEMAS[header["kind"]][1]

    def add(self, shard: int, row: dict):
        part = shard % self.of
        if self.held and (part != self.part or len(self.held) >= WRITE_ROWS):
            self._write()
        self.part = part
        self.held.append(row)

    def _write(self):
        if self.part not in self.files:
            path = Path(self.out) / v3.file_name(self.header["dataset"], self.part, self.of)
            self.files[self.part] = _File(path, self.schema.with_metadata(v3.metadata(self.header)))
        self.files[self.part].add(_table(self.held, self.schema))
        self.held = []

    def close(self):
        if self.held:
            self._write()
        for file in self.files.values():
            file.close()


def rebuild_dataset(store, chain: list, name: str, out=None) -> int:
    """Rebuild one dataset as it is on the chain's last day, and check it. Returns its number of records."""
    m = chain[-1]
    entry = _entries(m).get(name)
    of = m["layout"]["datasets"].get(name, 1)
    roots, writer = _Roots(of), _Out(out, entry["header"], of) if out and entry else None
    for (shard, _), row in dataset_stream(store, chain, name):
        roots.add(shard, row)
        if writer:
            writer.add(shard, row)
    if writer:
        writer.close()
    records, root, files = roots.found(name)
    if entry is None:
        if records:
            _fail(m["date"], name, f"{records} records rebuilt; the manifest doesn't list the dataset")
        return 0
    if (records, root) != (entry["records"], entry["root"]):
        _fail(m["date"], name, f"{records} records, root {root[:19]}; the manifest says {entry['records']}, {entry['root'][:19]}")
    if files != [(f["name"], f["records"], f["root"]) for f in entry["files"]]:
        _fail(m["date"], name, "its files' counts or roots aren't the manifest's")
    return records


def _report(mode: str, chain: list, signatures: dict, **more) -> dict:
    m = chain[-1]
    return {"mode": mode, "date": m["date"], "anchor": chain[0]["date"], "days": [d["date"] for d in chain],
            "records": m["records"], "relationships": m["relationships"], "linked": m["linked"],
            "snapshotRoot": m["snapshotRoot"], "signatures": signatures, "ok": True, **more}


def _signatures(store, chain, required) -> dict:
    return {m["date"]: check_signature(store, m["date"], required) for m in chain}


def rebuild(store, date: str, out=None, require_signature: bool = False, datasets=None, log=print) -> dict:
    """Rebuild every dataset of ``date``, one at a time, or only those named in ``datasets``. VerifyError (or
    FormatError) at the first that doesn't match its manifest."""
    chain = chain_of(store, date)
    signatures = _signatures(store, chain, require_signature)
    names = sorted({name for m in chain for name in _entries(m)})  # one that was emptied since must rebuild to nothing
    unknown = set(datasets or ()) - set(names)
    if unknown:
        raise VerifyError(f"no such dataset: {', '.join(sorted(unknown))}")
    done = {name: rebuild_dataset(store, chain, name, out) for name in sorted(datasets or names)}
    report = _report("full", chain, signatures, datasets=len(done), rows=sum(done.values()), complete=not datasets)
    log(json.dumps(report, indent=2))
    return report


# ---- the light check ----

def _check_documents(store, m: dict, entry: dict):
    """The dataset's DATASET.json and LICENSE.txt, if published this day: the files the manifest names, saying what it says."""
    name, header = entry["header"]["dataset"], entry["header"]
    for f in entry["documents"]:
        if not f["object"].startswith(m["date"] + "/"):
            continue  # published, and checked, on an earlier day of the chain
        path = store.fetch(f["object"])
        try:
            if sha256_file(path) != f["sha256"]:
                _fail(m["date"], f["name"], "the file doesn't match its SHA-256")
            text = path.read_text(encoding="utf-8")
        finally:
            store.done(path)
        if f["name"].endswith(".json"):
            if json.loads(text) != dataset_json(m["date"], {k: v for k, v in entry.items() if k != "documents"}):
                _fail(m["date"], name, "DATASET.json isn't what the manifest says")
        elif header["licence"]["name"] not in text:  # its wording may change with the code; whose licence it is may not
            _fail(m["date"], name, "LICENSE.txt doesn't name the dataset's licence")


def _check_day(store, m: dict, previous) -> int:
    """One day; returns how many change rows it has. ``previous``: the manifest of its base, or None."""
    before, today, rows = _entries(previous) if previous else {}, _entries(m), 0
    for name, entry in today.items():
        counted = Counter(row["op"] for _, row in _changes(store, m, entry))
        for op, word in OPS.items():
            if counted.pop(op, 0) != entry["changes"][word]:
                _fail(m["date"], name, f"its change files don't hold the manifest's {entry['changes'][word]} {word}")
        if counted:
            _fail(m["date"], name, f"unknown changes {sorted(map(str, counted))}")
        rows += sum(f["records"] for f in entry["changes"]["files"])
        _check_documents(store, m, entry)
        if previous is None:
            continue
        was = before.get(name) or {"records": 0, "root": None, "header": None}
        if was["records"] + entry["changes"]["added"] - entry["changes"]["deleted"] != entry["records"]:
            _fail(m["date"], name, f"{was['records']} records the day before and its changes don't make {entry['records']}")
        if was["root"] != entry["root"] and not entry["changes"]["files"]:
            _fail(m["date"], name, "its root changed without a change file")
        same = (was["root"], was["header"]) == (entry["root"], entry["header"])
        if entry["lastChanged"] != (was["lastChanged"] if same else m["date"]):
            _fail(m["date"], name, f"lastChanged {entry['lastChanged']} doesn't follow from the day before")
    for name in set(before) - set(today):
        if before[name]["records"]:
            _fail(m["date"], name, f"it had {before[name]['records']} records the day before and isn't listed")
    return rows


def check_chain(store, date: str, require_signature: bool = False, log=print) -> dict:
    """The light check of ``date``, back to the full snapshot it starts from. VerifyError (or FormatError) if anything
    doesn't add up."""
    chain = chain_of(store, date)
    signatures = _signatures(store, chain, require_signature)
    base = chain[0].get("base")
    previous = store.read_manifest(base["date"]) if base else None
    if previous is not None and previous["snapshotRoot"] != base["snapshotRoot"]:
        previous = None  # its base belongs to a chain that has been replaced: nothing to add up against
    rows = 0
    for m in chain:
        rows += _check_day(store, m, previous)
        previous = m
    report = _report("light", chain, signatures, datasets=len(chain[-1]["datasets"]), changeRows=rows)
    log(json.dumps(report, indent=2))
    return report


# ---- the proof ----

def _with(name, stream):
    return ((k, name, row) for k, row in stream)


def _entities(store, chain: list):
    """((shard, ID), {source: part}, its link or None) for every entity of the chain's last day, in order."""
    headers = {name: e["header"] for m in chain for name, e in _entries(m).items()}
    streams = [_with(name, dataset_stream(store, chain, name)) for name, h in sorted(headers.items())
               if h["kind"] != v3.RELATIONSHIPS]
    for k, found in groupby(heapq.merge(*streams, key=lambda kr: kr[0]), key=lambda kr: kr[0]):
        parts, link = {}, None
        for _, name, row in found:
            header = headers[name]
            if header["kind"] == v3.LINKS:
                if link is not None:
                    raise VerifyError(f"{k[1]} has links in two countries")
                link = row
            elif header["source"]["id"] in parts:
                raise VerifyError(f"{k[1]} has two parts from {header['source']['id']}")
            else:
                parts[header["source"]["id"]] = row
        yield k, parts, link


def _compare(ours, theirs, problems: list, what: str) -> int:
    """Walk two streams of (key, row or the reason there is none) in the same order; returns how many of theirs there were."""
    ours, theirs, total = iter(ours), iter(theirs), 0
    a, b = next(ours, None), next(theirs, None)
    while (a or b) and len(problems) < MAX_DIFFERENCES:
        if b is None or (a and a[0] < b[0]):
            problems.append(f"{what} {a[0][1]}: only in v3")
            a = next(ours, None)
            continue
        total += 1
        if a is None or b[0] < a[0]:
            problems.append(f"{what} {b[0][1]}: only in v2")
        else:
            row, want = a[1], b[1]
            if isinstance(row, str):
                problems.append(f"{what} {b[0][1]}: {row}")
            elif row != want:
                fields = sorted(c for c in set(row) | set(want) if row.get(c) != want.get(c))
                problems.append(f"{what} {b[0][1]}: {', '.join(fields)}")  # the fields' names, never their values
            a = next(ours, None)
        b = next(theirs, None)
    return total


def prove(store, v2_store, date: str, log=print) -> dict:
    """v3's ``date``, put back together, is exactly v2's. Both from their published files; VerifyError if not."""
    chain = chain_of(store, date)
    m = chain[-1]
    want = v2_store.read_manifest(date)
    if want is None:
        raise VerifyError(f"no v2 manifest for {date}")
    v2_chain = from_anchor(v2_store.read_manifest, want)
    if _shards(want) != _shards(m):
        raise VerifyError("v2 and v3 use different shard counts")
    for name in ("records", "relationships"):
        if m[name] != want[name]:
            raise VerifyError(f"{date}: {m[name]} {name} in v3, {want[name]} in v2")
    counted = Counter()

    def joined():
        for k, parts, link in _entities(store, chain):
            counted["merged" if link and link["mergedInto"] else "several" if link else "single"] += 1
            counted["parts"] += len(parts)
            try:
                yield k, join(link, parts)
            except (ValueError, KeyError) as exc:
                yield k, f"its parts don't fit its link ({type(exc).__name__})"

    problems = []
    records = _compare(joined(), v2.state_stream(v2_store, v2_chain, ENTITY_KIND), problems, "record")
    names = sorted({n for d in chain for n, e in _entries(d).items() if e["header"]["kind"] == v3.RELATIONSHIPS})
    ours = heapq.merge(*(dataset_stream(store, chain, n) for n in names), key=lambda kr: kr[0])
    relationships = _compare(ours, v2.state_stream(v2_store, v2_chain, RELATIONSHIP_KIND), problems, "relationship")
    if not problems:
        linked = {"records": counted["several"], "merged": counted["merged"],
                  "parts": counted["parts"] - counted["single"] - counted["merged"]}
        for name, found, said in (("records", records, m["records"]), ("relationships", relationships, m["relationships"]),
                                  ("linked", linked, m["linked"]),
                                  ("in several sources", counted["several"], want["inMoreThanOneSource"])):
            if found != said:
                problems.append(f"{name}: {found}; the manifest says {said}")
    report = {"mode": "prove", "date": date, "records": records, "relationships": relationships, "single": counted["single"],
              "several": counted["several"], "merged": counted["merged"], "snapshotRoot": m["snapshotRoot"],
              "v2Root": want["snapshotRoot"], "ok": not problems, "problems": problems}
    log(json.dumps(report, indent=2))
    if problems:
        raise VerifyError(f"{date}: v3 isn't v2: {problems[0]}" + (f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""))
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--date", required=True)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--bucket")
    where.add_argument("--dir", help="a copy of v3's place in the bucket: parts/ and one folder per day")
    ap.add_argument("--prefix", default="", help="with --bucket: where v3 is in it, ending in /")
    ap.add_argument("--v2-dir", help="prove, with --dir: a copy of v2's layout (with --bucket, v2 is at its top)")
    ap.add_argument("--mode", choices=("full", "light", "prove"), default="full")
    ap.add_argument("--dataset", action="append", help="full: only this dataset; may be given several times")
    ap.add_argument("--out", help="full: also write the rebuilt files here")
    ap.add_argument("--require-signature", action="store_true")
    a = ap.parse_args(argv)
    if a.mode == "prove" and a.dir and not a.v2_dir:
        ap.error("--mode prove with --dir needs --v2-dir")
    work = None
    if a.bucket:
        from google.cloud import storage

        work = tempfile.mkdtemp(prefix="rebuild-")
        bucket = storage.Client().bucket(a.bucket)
        store, v2_store = BucketStore(bucket, Path(work) / "v3", a.prefix), BucketStore(bucket, Path(work) / "v2")
    else:
        store, v2_store = DirStore(a.dir), DirStore(a.v2_dir) if a.v2_dir else None
    try:
        if a.mode == "full":
            rebuild(store, a.date, a.out, a.require_signature, a.dataset)
        elif a.mode == "light":
            check_chain(store, a.date, a.require_signature)
        else:
            prove(store, v2_store, a.date)
    except (VerifyError, FormatError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
