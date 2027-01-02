"""The snapshot format v3: one dataset per country and source, each under its source's own licence.

Design: docs repository, 04-designs/licence-pass-through-design.md §5.1 and licence-phase-2-plan.md. Nothing in the daily
cycle uses this yet: v2 (lc_core.snapshot_format) is what is built, loaded and released.

A dataset is named ``<country>/<source>`` ("GB/gb-coh"). Besides the sources' datasets there are:
- ``<country>/lei-commons``: lei-commons's own part (CC BY 4.0): which parts are one entity, and which of them is
  preferred for each field. It points to sources' values and never holds one;
- ``relationships/<source>``: the relationships a source publishes, under that source's licence.

Each has a header, published as ``DATASET.json`` with a ``LICENSE.txt``. Every Parquet file repeats the header's lasting
part (``file_header``) in its metadata, so a file copied on its own still says whose it is and under what terms. The
day, the counts and the checksums aren't in it: a file can't hold its own checksum, and a date would make a file
that didn't change differ from the one already stored.
"""

from __future__ import annotations

import json
import re

from . import licence as licences
from .snapshot_format import DATE, OBJECT, SHARDS, SOURCE_ID, FormatError

SCHEMA_VERSION = 3
GENERATED_BY = "lei-commons snapshot v3"
OWN = "lei-commons"  # lei-commons's own dataset in each country; no source may use the name
ENTITIES, LINKS, RELATIONSHIPS = "entities", "links", "relationships"
KINDS = (ENTITIES, LINKS, RELATIONSHIPS)
SCHEMAS = {ENTITIES: "lei-commons/part-normalised/v3", LINKS: "lei-commons/links/v3",
           RELATIONSHIPS: "lei-commons/relationships/v3"}
NORMALISED = "normalised"
DOCUMENTS = ("DATASET.json", "LICENSE.txt")  # published beside each dataset's files
BUCKET_PREFIX = "v3/"  # in the snapshots bucket: v3's own latest.json, days and parts, beside v2's
METADATA_KEY = b"lei-commons"  # the Parquet key-value metadata entry holding file_header, as JSON
COUNTRY = re.compile(r"^[A-Z]{2}$")
FILE = re.compile(r"^(?P<dataset>(?:[A-Z]{2}|relationships)/[a-z0-9][a-z0-9-]*)/part-(?P<part>\d{4})-of-(?P<of>\d{4})\.parquet$")
CHANGE_FILE = re.compile(r"^(?P<dataset>(?:[A-Z]{2}|relationships)/[a-z0-9][a-z0-9-]*)/changes-\d{4}\.parquet$")


def dataset_name(kind: str, source: str, country: str = None) -> str:
    """A dataset's name.

    >>> dataset_name(ENTITIES, "gb-coh", "GB"), dataset_name(LINKS, OWN, "GB"), dataset_name(RELATIONSHIPS, "gleif")
    ('GB/gb-coh', 'GB/lei-commons', 'relationships/gleif')
    """
    if kind not in KINDS:
        raise FormatError(f"unknown dataset kind {kind!r}")
    if not SOURCE_ID.match(source or ""):
        raise FormatError(f"bad source {source!r}")
    if (source == OWN) != (kind == LINKS):
        raise FormatError(f"{OWN}'s own dataset holds links, and only links")
    if kind == RELATIONSHIPS:
        return f"{RELATIONSHIPS}/{source}"
    if not COUNTRY.match(country or ""):
        raise FormatError(f"bad country {country!r}")
    return f"{country}/{source}"


def file_name(dataset: str, part: int, of: int) -> str:
    """A dataset's file, by its part (from 0). A record's part is its shard modulo ``of``.

    >>> file_name("GB/gb-coh", 0, 4)
    'GB/gb-coh/part-0001-of-0004.parquet'
    """
    if not (0 <= part < of <= SHARDS):
        raise FormatError(f"bad part {part} of {of}")
    name = f"{dataset}/part-{part + 1:04d}-of-{of:04d}.parquet"
    if not FILE.match(name):
        raise FormatError(f"bad file name {name}")
    return name


def change_file_name(dataset: str, number: int) -> str:
    """A dataset's change file of a day, from 0.

    >>> change_file_name("GB/gb-coh", 0)
    'GB/gb-coh/changes-0001.parquet'
    """
    name = f"{dataset}/changes-{number + 1:04d}.parquet"
    if not CHANGE_FILE.match(name):
        raise FormatError(f"bad change file name {name}")
    return name


def check_licence(record: dict, source: str) -> dict:
    """The licence record, checked, if its source can be split into a part. A no-derivatives source may only be
    passed on exactly as published (design §4.4), and the build has no verbatim parts yet: it is refused, never
    normalised."""
    record = licences.validate(record, source)
    if not record["permissions"]["adaptation"]:
        raise FormatError(f"source {source}: its licence allows no changes, so it needs a verbatim part, which isn't built yet")
    return record


def licence_block(record: dict) -> dict:
    """A licence record as the files show it. With no stated licence, ``name`` is the label shown instead."""
    return {"id": record["id"], "name": record["name"] if record["stated"] else record["label"], "url": record["url"],
            "version": record["version"], "class": record["class"], "stated": record["stated"], "label": record["label"],
            "permissions": dict(record["permissions"]), "attribution": record["attribution_text"],
            "notice": record["notice_text"], "termsUrl": record["terms_url"], "clickThrough": record["click_through"]}


def file_header(kind: str, source: dict, licence: dict, country: str = None) -> dict:
    """The header's lasting part. ``source`` is {id, publisher, name, datasetUrl} (lc_publish.snapshot.sources);
    ``licence`` is its licence record."""
    return {"dataset": dataset_name(kind, source["id"], country), "kind": kind, "schema": SCHEMAS[kind],
            "mode": NORMALISED, "country": country,
            "source": {"id": source["id"], "name": source.get("publisher"), "datasetName": source.get("name"),
                       "url": source.get("datasetUrl")},
            "licence": licence_block(check_licence(licence, source["id"])), "generatedBy": GENERATED_BY}


def metadata(header: dict) -> dict:
    """The Parquet key-value metadata for a file with this header: the same bytes for the same header."""
    return {METADATA_KEY: json.dumps(header, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")}


def read_metadata(found) -> dict:
    """The header in a Parquet file's metadata."""
    if not found or METADATA_KEY not in found:
        raise FormatError("the file carries no lei-commons header")
    return json.loads(found[METADATA_KEY])


def licence_text(header: dict) -> str:
    """LICENSE.txt: whose the dataset is, its licence or where its terms are, and what it asks of its user."""
    source, licence, may = header["source"], header["licence"], header["licence"]["permissions"]
    lines = [f"Dataset: {header['dataset']}", "Source: " + ", ".join(
        t for t in (source["name"] or source["id"], source["datasetName"]) if t), ""]
    if licence["stated"]:
        lines.append(f"Licence: {licence['name']} ({licence['id']})")
        if licence["url"]:
            lines.append(f"Licence text: {licence['url']}")
        if licence["termsUrl"]:
            lines.append(f"Terms of use: {licence['termsUrl']}")
    else:
        where = licence["termsUrl"] or licence["url"] or source["url"]
        lines.append(licence["label"] + (f": {where}" if where else ""))
    if licence["attribution"]:
        lines += ["", ("Credit to show: " if may["attribution"] else "Suggested credit: ") + licence["attribution"]]
    if licence["notice"] and licence["notice"] != licence["attribution"]:
        lines.append(f"Notice: {licence['notice']}")
    asks = [text for asked, text in (
        (not may["commercial"], "Commercial use is not allowed."),
        (may["share_alike"], "Share what you make from it under the same licence."),
        (may["indicate_changes"], "If you changed it, say so."),
        (may["no_endorsement"], "Don't suggest that the source endorses you.")) if asked]
    if asks:
        lines += [""] + asks
    if header["kind"] != LINKS:
        lines += ["", "lei-commons put the source's records into one common layout and gave each a directory ID. The "
                      "directory IDs are lei-commons's own."]
    return "\n".join(lines) + "\n"


def _check_changes(date: str, name: str, d: dict):
    changes, before = d.get("changes") or {}, ""
    files = changes.get("files") or []
    for f in files:
        found = CHANGE_FILE.match(f.get("name", ""))
        if not found or found["dataset"] != name:
            raise FormatError(f"dataset {name}: bad change file name {f.get('name')!r}")
        if f["name"] <= before:
            raise FormatError(f"dataset {name}: change file {f['name']} is repeated or out of order")
        before = f["name"]
        if f.get("object") != f"{date}/{f['name']}":
            raise FormatError(f"dataset {name}: bad object for {f['name']}")
    if sum(f["records"] for f in files) != sum(changes.get(k, 0) for k in ("added", "changed", "deleted")):
        raise FormatError(f"dataset {name}: its change files don't add up to its changes")
    if not d["records"] and not files:
        raise FormatError(f"dataset {name} has no records and no changes")


def _check_documents(m: dict, name: str, d: dict):
    """DATASET.json and LICENSE.txt, as last published: that day, or an earlier one since the full snapshot."""
    documents = d.get("documents") or []
    if [f.get("name") for f in documents] != [f"{name}/{title}" for title in DOCUMENTS]:
        raise FormatError(f"dataset {name}: it needs {' and '.join(DOCUMENTS)}")
    changed = d.get("lastChanged") or ""
    if not DATE.match(changed) or changed > m["date"]:
        raise FormatError(f"dataset {name}: bad lastChanged {changed!r}")
    for f in documents:
        day = f.get("object", "").split("/", 1)[0]
        if f.get("object") != f"{day}/{f['name']}" or not DATE.match(day) or not max(m["anchor"], changed) <= day <= m["date"]:
            raise FormatError(f"dataset {name}: bad object for {f['name']}")


def check_manifest(m: dict) -> dict:
    """Structural checks of a v3 manifest, its counts included; raises FormatError. (Roots are checked where they are
    computed, in lc_publish.)"""
    if not isinstance(m, dict) or m.get("schemaVersion") != SCHEMA_VERSION:
        raise FormatError("not a v3 manifest")
    for key in ("date", "kind", "anchor", "snapshotRoot", "records", "relationships", "linked", "datasets"):
        if key not in m:
            raise FormatError(f"manifest lacks {key}")
    if m["kind"] not in ("full", "changes") or not DATE.match(m["date"]) or not DATE.match(m["anchor"]):
        raise FormatError("manifest kind or dates malformed")
    if (m["kind"] == "full") != (m["anchor"] == m["date"]) or m["anchor"] > m["date"]:
        raise FormatError("a full snapshot is its own anchor, and a changes day's is earlier")
    base = m.get("base")
    if m["kind"] == "changes" and not base:
        raise FormatError("a changes day needs a base")
    if base and (not DATE.match(base.get("date", "")) or base["date"] >= m["date"] or not base.get("snapshotRoot")):
        raise FormatError("manifest base malformed")
    counts, last = dict.fromkeys(KINDS, 0), None
    for d in m["datasets"]:
        header = d.get("header") or {}
        name = header.get("dataset")
        if name != dataset_name(header.get("kind"), (header.get("source") or {}).get("id"), header.get("country")):
            raise FormatError(f"dataset {name!r} isn't named for its header")
        if last is not None and name <= last:
            raise FormatError(f"dataset {name} is repeated or out of order")
        last = name
        if (header.get("licence") or {}).get("class") not in licences.CLASSES:
            raise FormatError(f"dataset {name} has no licence")
        before = ""
        for f in d.get("files") or []:
            found = FILE.match(f.get("name", ""))
            if not found or found["dataset"] != name:
                raise FormatError(f"dataset {name}: bad file name {f.get('name')!r}")
            if f["name"] <= before:
                raise FormatError(f"dataset {name}: file {f['name']} is repeated or out of order")
            before = f["name"]
            if m["kind"] == "full" and not OBJECT.match(f.get("object", "")):
                raise FormatError(f"full snapshot file without an object: {f['name']}")
        if sum(f["records"] for f in d.get("files") or []) != d.get("records"):
            raise FormatError(f"dataset {name}: its files don't add up to its records")
        _check_changes(m["date"], name, d)
        _check_documents(m, name, d)
        counts[header["kind"]] += d["records"]
    linked = m["linked"]  # every part is one entity, except that a linked record's parts are one together
    if counts[ENTITIES] - linked["parts"] + linked["records"] != m["records"]:
        raise FormatError(f"{counts[ENTITIES]} parts, of which {linked['parts']} make {linked['records']} linked records, "
                          f"aren't the manifest's {m['records']} records")
    if counts[LINKS] != linked["records"] + linked["merged"]:
        raise FormatError(f"{counts[LINKS]} links, but {linked['records']} linked and {linked['merged']} merged records")
    if counts[RELATIONSHIPS] != m["relationships"]:
        raise FormatError(f"{counts[RELATIONSHIPS]} relationships; the manifest says {m['relationships']}")
    return m
