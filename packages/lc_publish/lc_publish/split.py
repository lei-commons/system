"""Each source's record as its own part, and lei-commons's links between them (snapshot v3, design §4.2).

``split`` stands beside v2's merge (lc_publish.snapshot.merge), which mixes the sources' fields into one record:
- a **part** is one source's record of one directory ID. It is made from that source's record alone, in the columns v2
  uses, with its own source in ``sources``; so a record with one source has exactly its v2 row, and hash;
- a **link** is lei-commons's own row, kept only where lei-commons adds something: an entity in several sources
  (which parts belong together and which one is preferred for each field), or an ID that merged into another. An entity
  with no link has one part, preferred throughout.

A link points to sources' values and never holds one, so no source's data leaves its own part. It does name each
part's identifier at its source: linking by identifier is what the owner accepted (2026-12-06, decision 13).

``preferred`` lists only the fields whose preferred part isn't the first of ``sources``; the rule is v2's merge order
(registers before GLEIF, earlier sources first; the status category goes with the status word). ``join`` follows
the links back to v2's row, and must give exactly it: that is how v3 is proven against v2 (``differences``). One case
would show as a difference though no value is lost: v2 fills a missing registryUrl from the whole merged record, a part
only from its own, so a source with a page for each record would have to give a record without its own number.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field

import pyarrow as pa
from lc_core import status as status_config
from lc_core import tombstone

from .snapshot import NESTED, SCALARS, country_of, entity_row

LINKED, MERGED = "linked", "merged"
LINK_COLUMNS = ["directoryId", "country", "kind", "sources", "sourceRecordIds", "preferred", "mergedInto"]
LINK_SCHEMA = pa.schema([(c, pa.string()) for c in LINK_COLUMNS])
POINTED = [c for c in SCALARS + NESTED if c not in ("directoryId", "statusCategory", "registryUrl")]
LEI_SOURCE = "gleif"  # identifies its records by LEI; every other source by its registration number


@dataclass
class Split:
    parts: dict = field(default_factory=dict)  # {source ID: {directory ID: row}}
    links: dict = field(default_factory=dict)  # {directory ID: link row}

    def linked(self) -> dict:
        """The manifest's ``linked`` counts: entities in several sources, their parts, and merged IDs."""
        rows = [r for r in self.links.values() if r["kind"] == LINKED]
        return {"records": len(rows), "parts": sum(r["sources"].count(",") + 1 for r in rows),
                "merged": len(self.links) - len(rows)}


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def source_record_id(source: str, row: dict):
    return row["lei"] if source == LEI_SOURCE else row["registrationNumber"]


def _preferred(held: list) -> dict:
    """{field: source} where it isn't the first source. ``held``: [(source, its record)] in merge order."""
    first, records = held[0][0], dict(held)

    def holder(name):
        return next((sid for sid, record in held if name in record), first)

    out = {name: holder(name) for name in POINTED}
    out["statusCategory"] = out["legalStatus"]  # the category is the preferred status word's
    # Where a record is shown: as the first source to give a page says. If that is empty, v2 fills in the first source's.
    page = holder("registryUrl")
    out["registryUrl"] = page if records[page].get("registryUrl") else first
    return {name: sid for name, sid in out.items() if sid != first}


def split(records_by_source: dict, order: list, by_id: dict = None, statuses=None, unmapped: Counter = None) -> Split:
    """{source ID: {directory ID: record}} into parts and links. ``order`` is the merge order, ``by_id`` the sources'
    credits (lc_publish.snapshot.sources), for registryUrl. Status words no map lists are counted in ``unmapped``, in
    every source that uses one (v2 counts only the preferred source's)."""
    unknown = set(records_by_source) - set(order)
    if unknown:  # a source the registry doesn't list must never be given an arbitrary place in the order
        raise ValueError(f"sources not in the registry: {sorted(unknown)}")
    statuses = statuses or status_config.default()
    out, holders, graves = Split(), {}, {}
    for sid in order:
        for rid, record in records_by_source.get(sid, {}).items():
            if tombstone.is_tombstone(record):
                graves.setdefault(rid, (sid, record))
                continue
            category, mapped = statuses.category(sid, record.get("legalStatus"))
            if not mapped and unmapped is not None:
                unmapped[f"{sid}: {record['legalStatus']}"] += 1
            out.parts.setdefault(sid, {})[rid] = entity_row({**record, "sources": [sid], "statusCategory": category}, by_id)
            holders.setdefault(rid, []).append((sid, record))
    for rid, held in holders.items():
        if len(held) < 2:
            continue
        preferred, records, first = _preferred(held), dict(held), held[0][0]
        where = {name: records[preferred.get(name, first)].get(name) for name in ("legalJurisdiction", "legalAddress")}
        out.links[rid] = {"directoryId": rid, "country": country_of(where), "kind": LINKED,
                          "sources": ",".join(sid for sid, _ in held),
                          "sourceRecordIds": _json({sid: source_record_id(sid, out.parts[sid][rid]) for sid, _ in held}),
                          "preferred": _json(preferred) if preferred else None, "mergedInto": None}
    for rid, (sid, record) in graves.items():
        if rid in holders:
            continue  # a live record holds the ID: as in v2, it keeps it and the tombstone is left out
        # What the record was called is its source's data, so it stays in the source's part; that it merged is ours.
        row = entity_row({**record, "sources": [sid], "statusCategory": tombstone.CATEGORY}, by_id)
        out.parts.setdefault(sid, {})[rid] = row
        out.links[rid] = {"directoryId": rid, "country": row["country"], "kind": MERGED, "sources": sid,
                          "sourceRecordIds": None, "preferred": None, "mergedInto": tombstone.merged_into(record)}
    return out


def join(link, parts: dict) -> dict:
    """The v2 row of one entity, from its published parts ({source ID: row}) and its link (None: it has one part)."""
    if link is None:
        if len(parts) != 1:
            raise ValueError(f"{len(parts)} parts and no link between them")
        return dict(next(iter(parts.values())))
    named = link["sources"].split(",")
    if set(named) != set(parts):
        raise ValueError(f"{link['directoryId']}: its link names {named}, its parts are {sorted(parts)}")
    preferred = json.loads(link["preferred"]) if link["preferred"] else {}
    row = {name: parts[preferred.get(name, named[0])][name] for name in parts[named[0]]}
    return {**row, "sources": link["sources"], "country": link["country"]}


def differences(found: Split, merged_rows: dict, limit: int = 20) -> list:
    """Where v3 isn't v2: every entity of ``merged_rows`` ({directory ID: v2 row}) put back together from its parts.
    [] when they agree."""
    parts = {}
    for sid, rows in found.parts.items():
        for rid, row in rows.items():
            parts.setdefault(rid, {})[sid] = row
    out = [f"{rid}: only in {'v2' if rid in merged_rows else 'v3'}" for rid in sorted(set(parts) ^ set(merged_rows))[:limit]]
    for rid in sorted(set(parts) & set(merged_rows)):
        if len(out) >= limit:
            break
        row, want = join(found.links.get(rid), parts[rid]), merged_rows[rid]
        if row != want:
            out.append(f"{rid}: {', '.join(sorted(k for k in set(row) | set(want) if row.get(k) != want.get(k)))}")
    return out
