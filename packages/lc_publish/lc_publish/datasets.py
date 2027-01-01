"""Writes a day of snapshot v3: a dataset per country and source, each with its licence (licence-phase-2-plan.md, step 3).

The daily build calls this in shadow (lc_publish.shadow). It works beside v2's build (lc_publish.snapshot), a shard at a time:
- ``shard_datasets`` makes one shard's share of every dataset from its split records (lc_publish.split). It needs no
  other shard, so worker processes can run it;
- ``Writer`` takes those in shard order and writes the day: on a full day every dataset's files; every day the
  changes of each dataset, tomorrow's state, ``manifest.json`` and ``NOTICE.txt``. ``DATASET.json`` and ``LICENSE.txt``
  are written for every dataset on a full day, and otherwise for those whose records or terms changed that day. The
  manifest names the latest of them for every dataset, with their checksums.

**Roots.** Anyone can recompute them from the published files. A dataset's rows are in shard order, then ID order. For
each shard with rows: r = the Merkle root of its rows' leaves, and the node leaf({"shard": n, "root": r}). A file's root,
and a dataset's, is the root over its shards' nodes: so a dataset's doesn't depend on how many files it is in. The
snapshot's is the root over leaf({"dataset": name, "root": its root}) of every dataset with records, in name order.

**State.** To find the day's changes, the build needs every part's dataset and hash as of the day before. An entity with
one part has exactly its v2 row, so v2's state already holds its hash: ``index.parquet`` adds only its dataset, in the
order of v2's state. ``several.parquet`` holds dataset and hash for the parts and links of all the others. The state therefore
belongs to one v2 state, whose root it names, and is refused with any other.
"""

from __future__ import annotations

import json
import shutil
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from lc_core import licence as licences
from lc_core import snapshot_v3 as v3
from lc_core.snapshot_format import ENTITY_KIND, RELATIONSHIP_KIND, SHARDS, days_between, parts_for

from .merkle import StreamingRoot, leaf, root
from .snapshot import (CHANGE_SCHEMA, COLUMNS, ENTITY_SCHEMA, RELATIONSHIP_CHANGE_SCHEMA, RELATIONSHIP_COLUMNS,
                       RELATIONSHIP_SCHEMA, _table, sha256_file)
from .split import LINK_COLUMNS, LINK_SCHEMA, Split
from .workers import diff_rows

SCHEMAS = {  # kind: (key, its files' columns, its change files' columns)
    v3.ENTITIES: ("directoryId", ENTITY_SCHEMA, CHANGE_SCHEMA),
    v3.LINKS: ("directoryId", LINK_SCHEMA, pa.schema([("op", pa.string()), *LINK_SCHEMA])),
    v3.RELATIONSHIPS: ("relationshipId", RELATIONSHIP_SCHEMA, RELATIONSHIP_CHANGE_SCHEMA)}
INDEX_SCHEMA = pa.schema([("shard", pa.int16()), ("dataset", pa.string())])
SEVERAL_SCHEMA = pa.schema([("shard", pa.int16()), ("dataset", pa.string()), ("id", pa.string()), ("h", pa.binary(16))])
STATE_FILES = {"index.parquet": INDEX_SCHEMA, "several.parquet": SEVERAL_SCHEMA}
# Most datasets are small: their rows are gathered over the shards into row groups of at least this many, and their
# files opened only to write one, so a day with a thousand datasets doesn't hold a thousand files open.
ROW_GROUP_MIN = 20_000
OPS = {"add": "added", "change": "changed", "delete": "deleted"}


class StateError(ValueError):
    """The previous state can't be used: v3 starts again with a full snapshot."""


# ---- one shard ----

@dataclass
class DatasetShard:
    """One shard's share of one dataset."""
    kind: str
    source: str
    country: str
    records: int
    root: str | None  # the Merkle root of its rows; None when it has none (all of them were deleted or moved)
    table: object = None  # its rows, when the day publishes its files
    changes: object = None  # its change rows as a table, or None
    counted: Counter = field(default_factory=Counter)  # {"add" | "change" | "delete": n}


@dataclass
class ShardDatasets:
    shard: int
    datasets: dict  # {dataset name: DatasetShard}
    entities: int = 0
    linked: Counter = field(default_factory=Counter)  # Split.linked()
    index: object = None  # tomorrow's state of this shard: two tables
    several: object = None


def dataset_shard(kind: str, source: str, country, rows: list, leaves: list, old, tables: bool) -> DatasetShard:
    """``rows`` in ID order with their leaves; ``old``: this shard's previous {ID: hash} of the dataset (used up), or None
    when there is no previous state."""
    key, schema, change_schema = SCHEMAS[kind]
    changed, counted = diff_rows(rows, key, leaves, old)
    return DatasetShard(kind, source, country, len(rows), root(leaves) if rows else None,
                        _table(rows, schema) if tables and rows else None,
                        _table(changed, change_schema) if changed else None, counted)


def shard_datasets(n: int, found: Split, old: dict | None, tables: bool, leaves_of: dict = None) -> ShardDatasets:
    """Shard ``n``'s share of every country's datasets. ``old`` is its previous state ({dataset: {ID: hash}},
    State.shard), or None; ``tables``: the day publishes the datasets' files. ``leaves_of`` ({id(row): leaf}) gives the
    leaves already made, for the rows that are v2's very own."""
    about, rows, where, leaves_of = {}, defaultdict(list), {}, leaves_of or {}

    def put(kind, source, row):
        place = (kind, source, row["country"])
        if place not in about:
            about[place] = v3.dataset_name(kind, source, row["country"])
        rows[about[place]].append(row)
        return about[place]

    for sid, records in found.parts.items():
        for rid, row in records.items():
            name = put(v3.ENTITIES, sid, row)
            where[rid] = None if rid in found.links else name
    for row in found.links.values():
        put(v3.LINKS, v3.OWN, row)
    places = {name: place for place, name in about.items()}
    for name in old or ():
        if name not in places:  # every row it had here is gone
            country, source = name.split("/")
            places[name] = (v3.LINKS if source == v3.OWN else v3.ENTITIES, source, country)
    datasets, several = {}, []
    for name in sorted(places):
        kind, source, country = places[name]
        mine = sorted(rows.get(name, ()), key=lambda r: r["directoryId"])
        leaves = [leaves_of.get(id(r)) or leaf(r) for r in mine]
        datasets[name] = dataset_shard(kind, source, country, mine, leaves,
                                       None if old is None else old.get(name, {}), tables)
        several += [(name, r["directoryId"], h[:16]) for r, h in zip(mine, leaves) if r["directoryId"] in found.links]
    ids = sorted(where)
    return ShardDatasets(
        n, datasets, len(ids), Counter(found.linked()),
        pa.table({"shard": [n] * len(ids), "dataset": [where[i] for i in ids]}, schema=INDEX_SCHEMA) if ids else None,
        pa.table({"shard": [n] * len(several), "dataset": [s[0] for s in several], "id": [s[1] for s in several],
                  "h": [s[2] for s in several]}, schema=SEVERAL_SCHEMA) if several else None)


# ---- the previous state ----

class State:
    """The previous day's v3 state, read with v2's. ``previous`` is that day's v3 manifest, ``v2_root`` the snapshotRoot of
    the v2 state that will be read with it. StateError if they don't belong together or a file is damaged."""

    def __init__(self, directory: Path, previous: dict, v2_root: str):
        self.directory = Path(directory)
        try:
            about = json.loads((self.directory / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StateError(f"no readable v3 state: {type(exc).__name__}") from exc
        if about.get("schemaVersion") != v3.SCHEMA_VERSION or about.get("snapshotRoot") != previous["snapshotRoot"]:
            raise StateError(f"the v3 state isn't that of {previous['date']}'s manifest")
        if about.get("v2Root") != v2_root:
            raise StateError("the v3 state belongs to another v2 state")
        for name in STATE_FILES:
            path = self.directory / name
            if not path.exists() or sha256_file(path) != about["files"].get(name):
                raise StateError(f"the v3 state's {name} is missing or damaged")

    def _read(self, name: str, n: int, columns: list) -> list:
        table = pq.read_table(self.directory / name, filters=[("shard", "=", n)], columns=columns)
        return [table.column(c).to_pylist() for c in columns]

    def shard(self, n: int, v2: dict) -> dict:
        """{dataset: {ID: hash}} of shard ``n``. ``v2`` is the same shard of v2's state, as read and not yet used up."""
        names, = self._read("index.parquet", n, ["dataset"])
        if len(names) != len(v2):
            raise StateError(f"shard {n}: {len(names)} entities in the v3 state, {len(v2)} in v2's")
        out, unnamed = defaultdict(dict), set()
        for name, (rid, h) in zip(names, v2.items()):
            if name is None:
                unnamed.add(rid)
            else:
                out[name][rid] = h
        found = set()
        for name, rid, h in zip(*self._read("several.parquet", n, ["dataset", "id", "h"])):
            out[name][rid] = h
            found.add(rid)
        if found != unnamed:
            raise StateError(f"shard {n}: the v3 state's two files don't name the same entities")
        return dict(out)


# ---- the day ----

def terms(licence_records: dict = None, path=None) -> dict:
    """{source ID as records carry it: (who it is, its licence record)}, for every production source.
    ``licence_records`` is {registry ID: record}, the registry's own by default; the job will pass those with the admin's
    edits applied (lc_core.licence.effective_records)."""
    from lc_core.sources import merge_order

    found = licences.records(path) if licence_records is None else licence_records
    return {p["records_as"]: ({"id": p["records_as"], "publisher": p["name"], "name": p["dataset"], "datasetUrl": p["url"]},
                              found[p["id"]]) for p in merge_order(path)}


def plan(date: str, previous: dict | None, settings, *, v2: dict = None, v2_writes_parts: bool = False,
         force_full: str = None, shards: int = SHARDS) -> dict | None:
    """Decide v3's day, as lc_publish.snapshot.plan does for v2's; None: no v3 today.

    A full snapshot of v3 waits for a day when v2 writes no parts, because the disk is the job's memory and both may
    not fit. A chain that has waited a second ``full_every_days`` goes ahead regardless. ``v2`` is the last v2
    manifest: it gives the first v3 day its layout. Without a day's changes, a full snapshot has no base."""
    target = settings.part_target_records
    if previous is not None and (previous["layout"]["shards"] != shards):
        previous, force_full = None, "the shard count changed"
    if previous is None or force_full:
        if v2_writes_parts:
            return None
        counts = {d["header"]["dataset"]: d["records"] for d in previous["datasets"]} if previous else _v2_counts(v2)
        return {"kind": "full", "why": force_full or "the first v3 snapshot", "base": None,
                "layout": {name: parts_for(c, target) for name, c in sorted(counts.items())}}
    base = {"date": previous["date"], "snapshotRoot": previous["snapshotRoot"]}
    since, every = days_between(previous["anchor"], date), settings.full_every_days
    why = f"{since} days since the last full snapshot"
    if since >= every and (not v2_writes_parts or since >= 2 * every):
        return {"kind": "full", "why": why, "base": base,
                "layout": {d["header"]["dataset"]: parts_for(d["records"], target) for d in previous["datasets"]}}
    return {"kind": "changes", "why": why + ("; v2 writes its parts today" if since >= every else ""), "base": base,
            "layout": dict(previous["layout"]["datasets"])}


def _v2_counts(manifest: dict | None) -> Counter:
    """About how many records each dataset will have, from a v2 manifest (a part's own country can differ)."""
    counts = Counter()
    for p in (manifest or {}).get("parts", []):
        if p["kind"] != ENTITY_KIND:
            continue  # relationships: far below a file's target
        for sid in p["sources"]:
            counts[v3.dataset_name(v3.ENTITIES, sid, p["country"])] += p["records"]
        if len(p["sources"]) > 1:
            counts[v3.dataset_name(v3.LINKS, v3.OWN, p["country"])] += p["records"]
    return counts


class _File:
    """A Parquet file, opened when it has its first row group."""

    def __init__(self, path: Path, schema):
        self.path, self.schema, self.records = path, schema, 0
        self._held, self._rows, self._writer = [], 0, None

    def add(self, table):
        self._held.append(table)
        self._rows += len(table)
        self.records += len(table)
        if self._rows >= ROW_GROUP_MIN:
            self._flush()

    def _flush(self):
        if self._writer is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._writer = pq.ParquetWriter(self.path, self.schema, compression="zstd")
        self._writer.write_table(pa.concat_tables(self._held))
        self._held, self._rows = [], 0

    def close(self):
        if self._held:
            self._flush()
        if self._writer:
            self._writer.close()

    def abandon(self):
        """Close it without writing what is held: the day failed."""
        self._held = []
        if self._writer:
            self._writer.close()

    def about(self) -> dict:
        return {"records": self.records, "sha256": sha256_file(self.path), "bytes": self.path.stat().st_size}


class _Dataset:
    """One dataset's files, roots and changes as its shards come in."""

    def __init__(self, out: Path, header: dict, of: int, write: bool, max_rows: int):
        self.out, self.header, self.of, self.write, self.max_rows = out, header, of, write, max_rows
        self.name = header["dataset"]
        _, schema, change_schema = SCHEMAS[header["kind"]]
        self.schema = schema.with_metadata(v3.metadata(header))
        self.change_schema = change_schema.with_metadata(v3.metadata(header))
        self.root, self.records, self.counted, self.last = StreamingRoot(), 0, Counter(), -1
        self.parts = {}  # {part: (its root, its records, its file)}
        self.changes = []

    def add(self, n: int, got: DatasetShard):
        if n <= self.last:  # roots and files depend on the order
            raise ValueError(f"{self.name}: shard {n} after shard {self.last}")
        self.last = n
        self.counted.update(got.counted)
        if got.records:
            node, part = leaf({"shard": n, "root": got.root}), n % self.of
            if part not in self.parts:
                path = self.out / "parts" / v3.file_name(self.name, part, self.of)
                self.parts[part] = [StreamingRoot(), 0, _File(path, self.schema) if self.write else None]
            held = self.parts[part]
            held[0].add(node)
            held[1] += got.records
            if self.write:
                held[2].add(got.table)
            self.root.add(node)
            self.records += got.records
        changes = got.changes
        while changes is not None and len(changes):
            if not self.changes or self.changes[-1].records >= self.max_rows:
                path = self.out / "day" / v3.change_file_name(self.name, len(self.changes))
                self.changes.append(_File(path, self.change_schema))
            file = self.changes[-1]
            take = min(len(changes), self.max_rows - file.records)
            file.add(changes.slice(0, take))
            changes = changes.slice(take)

    def files(self) -> list:
        return [f for _, _, f in self.parts.values() if f] + self.changes

    def entry(self, date: str, previous: dict | None) -> dict:
        """Its entry in the manifest; its files must be closed."""
        files = []
        for part in sorted(self.parts):
            part_root, records, file = self.parts[part]
            entry = {"name": v3.file_name(self.name, part, self.of), "records": records, "root": part_root.hexdigest()}
            if file:
                entry |= file.about()
                entry["object"] = f"parts/{entry['sha256'].split(':', 1)[1]}.parquet"
            files.append(entry)
        changes = []
        for i, file in enumerate(self.changes):
            name = v3.change_file_name(self.name, i)
            changes.append({"name": name, **file.about(), "object": f"{date}/{name}"})
        out = {"header": self.header, "records": self.records, "root": self.root.hexdigest(), "files": files,
               "changes": {"files": changes, **{word: self.counted[op] for op, word in OPS.items()}}}
        if self.write:
            out["bytes"] = sum(f["bytes"] for f in files)
        same = previous and previous["root"] == out["root"] and previous["header"] == self.header
        return out | {"lastChanged": previous["lastChanged"] if same else date}


class Writer:
    """Writes one day into ``out`` (parts/, day/, state/, manifest.json, NOTICE.txt) from its shards, in order.

    ``decided`` is ``plan``'s answer, ``previous`` the last v3 manifest. ``terms`` is {source ID: (who it is, licence
    record)}, ``own`` the same pair for lei-commons. A source without terms, or whose licence allows no changes, stops the
    day. Use it as a context manager: a failed day leaves no open file."""

    def __init__(self, out: Path, date: str, decided: dict, *, settings, terms: dict, own: tuple, previous: dict = None,
                 shards: int = SHARDS):
        self.out, self.date, self.decided, self.settings, self.shards = Path(out), date, decided, settings, shards
        self.terms, self.previous = {**terms, v3.OWN: own}, previous
        self.full = decided["kind"] == "full"
        self.datasets, self.entities, self.linked, self.last = {}, 0, Counter(), -1
        for sub in ("parts", "day", "state"):
            shutil.rmtree(self.out / sub, ignore_errors=True)
            (self.out / sub).mkdir(parents=True)
        for name in ("manifest.json", "NOTICE.txt"):
            (self.out / name).unlink(missing_ok=True)
        self._state = {name: pq.ParquetWriter(self.out / "state" / name, schema, compression="zstd")
                       for name, schema in STATE_FILES.items()}

    def __enter__(self):
        return self

    def __exit__(self, kind, *_):
        for writer in self._state.values():
            writer.close()
        if kind:
            for dataset in self.datasets.values():
                for file in dataset.files():
                    file.abandon()

    def _add(self, n: int, name: str, got: DatasetShard):
        if name not in self.datasets:
            if got.source not in self.terms:
                raise v3.FormatError(f"source {got.source} has no licence record")
            source, licence = self.terms[got.source]
            self.datasets[name] = _Dataset(self.out, v3.file_header(got.kind, source, licence, got.country),
                                           self.decided["layout"].get(name, 1), self.full,
                                           self.settings.change_file_max_rows)
        self.datasets[name].add(n, got)

    def add(self, shard: ShardDatasets):
        """The next shard's entities and links."""
        if shard.shard != self.last + 1:
            raise ValueError(f"shard {shard.shard} after shard {self.last}")
        self.last = shard.shard
        for name, got in shard.datasets.items():
            self._add(shard.shard, name, got)
        self.entities += shard.entities
        self.linked.update(shard.linked)
        for name, table in (("index.parquet", shard.index), ("several.parquet", shard.several)):
            if table is not None:
                self._state[name].write_table(table)

    def add_relationships(self, n: int, source: str, rows: list, leaves: list, old: dict | None):
        """A shard of the relationships ``source`` publishes: v2's rows, with v2's leaves and previous state."""
        got = dataset_shard(v3.RELATIONSHIPS, source, None, rows, leaves, old, self.full)
        if got.records or got.changes is not None:
            self._add(n, v3.dataset_name(v3.RELATIONSHIPS, source), got)

    def _documents(self, entry: dict) -> list:
        """Write the dataset's DATASET.json and LICENSE.txt, and return their entries."""
        texts = {"DATASET.json": _pretty(dataset_json(self.date, entry)), "LICENSE.txt": v3.licence_text(entry["header"])}
        out = []
        for title in v3.DOCUMENTS:
            name = f"{entry['header']['dataset']}/{title}"
            path = self.out / "day" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(texts[title], encoding="utf-8")
            out.append({"name": name, "sha256": sha256_file(path), "bytes": path.stat().st_size, "object": f"{self.date}/{name}"})
        return out

    def finish(self, v2_root: str) -> dict:
        """Close the files, and write the manifest, the headers and the state, which belongs to the day's v2 state."""
        if self.last != self.shards - 1:
            raise ValueError(f"only {self.last + 1} of {self.shards} shards")
        before = {d["header"]["dataset"]: d for d in (self.previous or {}).get("datasets", [])}
        entries = []
        for name in sorted(self.datasets):
            dataset = self.datasets[name]
            for file in dataset.files():
                file.close()
            if dataset.records or dataset.changes:  # emptied today: listed once more, with what was deleted
                entries.append(dataset.entry(self.date, before.get(name)))
        for d in entries:
            name = d["header"]["dataset"]
            d["documents"] = (self._documents(d) if self.full or d["lastChanged"] == self.date
                              else before[name]["documents"])
        by_kind, by_source, by_class = Counter(), Counter(), Counter()
        for d in entries:
            by_kind[d["header"]["kind"]] += d["records"]
            by_source[d["header"]["source"]["id"]] += d["records"] if d["header"]["kind"] == v3.ENTITIES else 0
            by_class[d["header"]["licence"]["class"]] += d["records"]
        manifest = v3.check_manifest({
            "schemaVersion": v3.SCHEMA_VERSION, "date": self.date, "kind": self.decided["kind"], "why": self.decided["why"],
            "base": self.decided["base"], "anchor": self.date if self.full else self.previous["anchor"],
            "records": self.entities, "relationships": by_kind[v3.RELATIONSHIPS],
            "linked": {k: self.linked[k] for k in ("records", "parts", "merged")},
            "recordsPerSource": {k: n for k, n in sorted(by_source.items()) if n},
            "recordsPerLicenceClass": {k: n for k, n in sorted(by_class.items()) if n},
            "snapshotRoot": snapshot_root(entries), "datasets": entries,
            "columns": {v3.ENTITIES: COLUMNS, v3.LINKS: LINK_COLUMNS, v3.RELATIONSHIPS: RELATIONSHIP_COLUMNS},
            "layout": {"targetRecords": self.settings.part_target_records, "shards": self.shards,
                       "datasets": {name: d.of for name, d in sorted(self.datasets.items()) if d.records}},
            "settings": {"fullEveryDays": self.settings.full_every_days}})
        (self.out / "NOTICE.txt").write_text(notice(manifest), encoding="utf-8")
        for writer in self._state.values():
            writer.close()
        (self.out / "state" / "state.json").write_text(_pretty(
            {"schemaVersion": v3.SCHEMA_VERSION, "date": self.date, "snapshotRoot": manifest["snapshotRoot"], "v2Root": v2_root,
             "files": {name: sha256_file(self.out / "state" / name) for name in STATE_FILES}}), encoding="utf-8")
        (self.out / "manifest.json").write_text(_pretty(manifest), encoding="utf-8")  # last: the day is complete
        return manifest


def _pretty(value) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def snapshot_root(entries: list) -> str:
    return root([leaf({"dataset": d["header"]["dataset"], "root": d["root"]}) for d in entries if d["records"]])


def dataset_json(date: str, entry: dict) -> dict:
    """DATASET.json: the header, with the day's figures and files."""
    return {**entry["header"], "date": date, **{k: v for k, v in entry.items() if k != "header"}}


def notice(manifest: dict) -> str:
    """NOTICE.txt: every source's licence and credit, lei-commons's own first."""
    lines = [f"lei-commons snapshot {manifest['date']} (v3)", "",
             "An independent open directory. Not affiliated with GLEIF, and does not issue LEIs.", "",
             "Each dataset is under its own source's licence: see the LICENSE.txt beside it.", ""]
    seen = {}
    for d in manifest["datasets"]:
        seen.setdefault(d["header"]["source"]["id"], d["header"])
    for sid in sorted(seen, key=lambda s: (s != v3.OWN, s)):
        source, licence = seen[sid]["source"], seen[sid]["licence"]
        where = "" if licence["stated"] else f": {licence['termsUrl'] or licence['url'] or source['url'] or ''}".rstrip(": ")
        texts = [licence["attribution"], licence["notice"] if licence["notice"] != licence["attribution"] else None]
        lines.append(" ".join([f"{source['datasetName'] or source['name'] or sid} ({licence['name']}{where}).",
                               *(t for t in texts if t)]))
    return "\n".join(lines) + "\n"


def build(readers: dict, out: Path, date: str, decided: dict, *, settings, terms: dict, own: tuple, v2_root: str,
          previous: dict = None, state: State = None, v2_state: dict = None, relationships: tuple = None,
          shards: int = SHARDS) -> dict:
    """A whole day by itself, one shard after another. ``readers`` maps a source ID to ``read(n)``; ``v2_state`` is the
    previous v2 state ({kind: StateReader}) that ``state`` belongs to; ``relationships`` is (source ID, rows(n)), v2's published
    rows of the shard in ID order; ``v2_root`` is the day's v2 snapshotRoot."""
    from .snapshot import sources
    from .split import split

    if (decided["base"] is None) != (state is None) or (state is None) != (v2_state is None):
        raise ValueError("a base, the v3 state and the v2 state go together")
    registered = sources()
    order, by_id = [s["id"] for s in registered], {s["id"]: s for s in registered}
    with Writer(out, date, decided, settings=settings, terms=terms, own=own, previous=previous, shards=shards) as writer:
        for n in range(shards):
            old = state.shard(n, v2_state[ENTITY_KIND].shard(n)) if state else None
            found = split({sid: read(n) for sid, read in readers.items()}, order, by_id)
            writer.add(shard_datasets(n, found, old, writer.full))
        gone = [d["header"]["source"]["id"] for d in (previous or {}).get("datasets", [])
                if state and d["header"]["kind"] == v3.RELATIONSHIPS and d["records"]]
        if relationships or gone:  # a source with none today had all of yesterday's deleted
            source, read = relationships or (gone[0], lambda n: [])
            for n in range(shards):
                rows = read(n)
                writer.add_relationships(n, source, rows, [leaf(r) for r in rows],
                                         v2_state[RELATIONSHIP_KIND].shard(n) if state else None)
        return writer.finish(v2_root)
