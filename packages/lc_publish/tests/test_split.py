"""Snapshot v3's split: one part per source, links that only point, and v2's records exactly when put back together."""

import copy
import json
import random
from collections import Counter

import pytest
from lc_core import tombstone
from lc_core.snapshot_format import FormatError
from lc_publish.merkle import leaf
from lc_publish.snapshot import COLUMNS, NESTED, SCALARS, entity_row, merge, sources
from lc_publish.split import LINK_COLUMNS, Split, differences, join, split
from lc_publish.testing import World

REGISTERED = sources()
ORDER, BY_ID = [s["id"] for s in REGISTERED], {s["id"]: s for s in REGISTERED}
COLOMBIA, GLEIF = "co-rues", "gleif"


def v2_rows(records):
    merged = merge(copy.deepcopy(records), ORDER)
    return {rid: entity_row(r, BY_ID) for rid, r in merged.items()}


def check(records) -> Split:
    """Split the records, and put them back together as v2's."""
    found = split(records, ORDER, BY_ID)
    assert differences(found, v2_rows(records)) == []
    return found


THREE = {  # one entity in three sources, each naming it in its own way
    "gb-coh": {"ID1": {"directoryId": "ID1", "legalName": "COH NAME", "registrationNumber": "00445790",
                       "legalStatus": "Active", "legalJurisdiction": "GB"}},
    COLOMBIA: {"ID1": {"directoryId": "ID1", "legalName": "RUES NAME", "registrationNumber": "900", "website": "www.rues-site.co",
                       "legalForm": "RUES FORM", "legalAddress": {"country": "CO", "city": "BOGOTA"}}},
    GLEIF: {"ID1": {"directoryId": "ID1", "lei": "L" * 20, "legalName": "GLEIF NAME", "legalForm": "GLEIF FORM",
                    "legalStatus": "ACTIVE", "headquartersAddress": {"country": "GB"}}}}


def test_a_record_in_three_sources_is_three_parts_with_pointers_in_merge_order():
    """E1."""
    found = check(THREE)
    assert {sid: list(rows) for sid, rows in found.parts.items()} == {"gb-coh": ["ID1"], COLOMBIA: ["ID1"], GLEIF: ["ID1"]}
    link = found.links["ID1"]
    named = link["sources"].split(",")
    assert named == [sid for sid in ORDER if sid in THREE] and named[-1] == GLEIF
    preferred = json.loads(link["preferred"])
    assert preferred["lei"] == GLEIF and preferred["headquartersAddress"] == GLEIF and preferred["website"] == COLOMBIA
    assert named[0] not in preferred.values()  # only what differs from the first source is listed
    assert json.loads(link["sourceRecordIds"]) == {"gb-coh": "00445790", COLOMBIA: "900", GLEIF: "L" * 20}
    assert found.linked() == {"records": 1, "parts": 3, "merged": 0}


def test_no_sources_values_are_in_another_part_or_in_the_link():
    """E3: Colombia's is share-alike; its words appear in its own part only."""
    found = check(THREE)
    for sid, words in {"gb-coh": ["COH NAME"], COLOMBIA: ["RUES NAME", "RUES FORM", "rues-site", "BOGOTA"],
                       GLEIF: ["GLEIF NAME", "GLEIF FORM"]}.items():
        for word in words:
            holding = [s for s in found.parts if word in json.dumps(found.parts[s])]
            assert holding == [sid] and word not in json.dumps(found.links)
    assert list(found.links["ID1"]) == LINK_COLUMNS


def test_a_part_is_made_from_its_own_source_alone():
    alone = {sid: split({sid: rows}, ORDER, BY_ID).parts[sid]["ID1"] for sid, rows in THREE.items()}
    together = check(THREE)
    assert {sid: rows["ID1"] for sid, rows in together.parts.items()} == alone
    assert all(row["sources"] == sid and list(row) == COLUMNS for sid, row in alone.items())


def test_the_status_category_is_each_parts_own():
    """E5."""
    records = {"gb-coh": {"ID1": {"directoryId": "ID1", "legalName": "A", "legalStatus": "Liquidation", "legalJurisdiction": "GB"}},
               GLEIF: {"ID1": {"directoryId": "ID1", "legalName": "A", "legalStatus": "ACTIVE"}}}
    found = check(records)
    assert found.parts["gb-coh"]["ID1"]["statusCategory"] == "in-liquidation"
    assert found.parts[GLEIF]["ID1"]["statusCategory"] == "active"
    assert found.links["ID1"]["preferred"] is None  # the first source is preferred throughout


def test_the_category_goes_with_the_status_word_when_the_first_source_has_none():
    records = {"gb-coh": {"ID1": {"directoryId": "ID1", "legalName": "A", "legalJurisdiction": "GB"}},
               GLEIF: {"ID1": {"directoryId": "ID1", "legalName": "A", "legalStatus": "ACTIVE"}}}
    preferred = json.loads(check(records).links["ID1"]["preferred"])
    assert preferred == {"legalStatus": GLEIF, "statusCategory": GLEIF}


def test_tombstones_are_carried_over():
    """E4: the old name stays in the source's part; that it merged, and into what, is lei-commons's link."""
    gone = {"directoryId": "OLD", "legalName": "OLD NAME", "legalJurisdiction": "US-OR", "registrationNumber": "7"}
    found = check({GLEIF: {"OLD": tombstone.make(gone, "NEW"), "NEW": {**gone, "directoryId": "NEW", "lei": "M" * 20}}})
    assert found.parts[GLEIF]["OLD"]["statusCategory"] == "merged" and found.parts[GLEIF]["OLD"]["legalName"] == "OLD NAME"
    assert list(found.links) == ["OLD"]
    link = found.links["OLD"]
    assert (link["kind"], link["mergedInto"], link["country"]) == ("merged", "NEW", "US") and "OLD NAME" not in json.dumps(link)
    assert found.linked() == {"records": 0, "parts": 0, "merged": 1}


def test_a_live_record_keeps_its_id_from_a_tombstone():
    gone = tombstone.make({"directoryId": "ID1", "legalName": "OLD", "legalJurisdiction": "GB"}, "NEW")
    found = check({"gb-coh": {"ID1": THREE["gb-coh"]["ID1"]}, GLEIF: {"ID1": gone}})
    assert list(found.parts) == ["gb-coh"] and not found.links


def test_a_record_with_one_source_has_exactly_its_v2_row_and_hash():
    world = World(n=300)
    world.mutate()
    found, v2 = check(world.sources), v2_rows(world.sources)
    alone = [(sid, rid) for sid, rows in found.parts.items() for rid in rows if rid not in found.links]
    assert len(alone) > 500 and found.links
    assert all(leaf(found.parts[sid][rid]) == leaf(v2[rid]) for sid, rid in alone)
    counts = found.linked()
    assert sum(len(rows) for rows in found.parts.values()) - counts["parts"] + counts["records"] == len(v2)


def _value(rng, name, sid, rid):
    """A value for a field, sometimes an empty one, as stores hold them."""
    if rng.random() < 0.15:
        return rng.choice([None, ""]) if name in SCALARS else rng.choice([None, [], {}])
    if name == "legalJurisdiction":
        return rng.choice(["GB", "US-OR", "CO", "XYZ"])
    if name in ("legalAddress", "headquartersAddress"):
        return {"city": f"{sid} town", **({"country": rng.choice(["GB", "de", "US"])} if rng.random() < 0.8 else {})}
    if name in NESTED:
        return [f"{sid} {name}"]
    if name == "legalStatus":
        return rng.choice(["Active", "ACTIVE", "Dissolved", "a word no map lists"])
    if name == "website":
        return rng.choice([f"www.{sid}.example", f"https://{sid}.example/x", "not an address", "a@b.example"])
    return f"{sid} {name} {rid}"


def test_any_mixture_of_sources_and_fields_comes_back_as_v2():
    """3,000 made-up entities over every production source: fields missing, empty or odd, in any combination."""
    rng = random.Random(20270101)
    fields = [c for c in SCALARS + NESTED if c not in ("directoryId", "statusCategory", "labels")]
    records, several = {}, 0
    for i in range(3000):
        rid, held = f"ID{i:05d}", rng.sample(ORDER, rng.choice([1, 2, 2, 3, 4]))
        if rng.random() < 0.3:  # GLEIF is in most entities with several sources, and is where tombstones are
            held = [GLEIF] if rng.random() < 0.3 else [*{*held, GLEIF}]
        several += len(held) > 1
        for sid in held:
            record = {"directoryId": rid, **{f: _value(rng, f, sid, rid) for f in fields if rng.random() < 0.7}}
            # A source with a page for each record always gives what its address needs (its number, GLEIF's LEI).
            record |= {"registrationNumber": f"{sid}-{i}", "lei": f"LEI{i}"} if BY_ID[sid]["recordUrl"] else {}
            if sid == GLEIF and rng.random() < 0.1:
                record = tombstone.make({**record, "legalName": "GONE", "legalJurisdiction": "GB", "registrationNumber": "1",
                                         "legalAddress": None}, "ELSEWHERE")
            records.setdefault(sid, {})[rid] = record
    found = check(records)
    assert several > 2000 and found.linked()["records"] > 1500 and found.linked()["merged"] > 10


def test_differences_are_found():
    """The proof isn't a formality: a changed value, a wrong pointer and a missing record all show."""
    v2 = v2_rows(THREE)
    edited = split(THREE, ORDER, BY_ID)
    edited.parts["gb-coh"]["ID1"]["legalName"] = "ANOTHER"
    edited.parts[COLOMBIA]["ID1"]["legalName"] = "ANOTHER"
    assert differences(edited, v2) == ["ID1: legalName"]
    edited = split(THREE, ORDER, BY_ID)
    edited.links["ID1"]["preferred"] = None
    assert "lei" in differences(edited, v2)[0]
    assert differences(split(THREE, ORDER, BY_ID), {**v2, "ID2": v2["ID1"]}) == ["ID2: only in v2"]
    assert differences(split(THREE, ORDER, BY_ID), {}) == ["ID1: only in v3"]


def test_parts_that_dont_fit_their_link_are_refused():
    found = split(THREE, ORDER, BY_ID)
    parts = {sid: rows["ID1"] for sid, rows in found.parts.items()}
    with pytest.raises(ValueError, match="no link between them"):
        join(None, parts)
    del parts[GLEIF]
    with pytest.raises(ValueError, match="its link names"):
        join(found.links["ID1"], parts)


def test_unmapped_words_are_counted_in_every_source_and_an_unlisted_source_is_refused():
    records = copy.deepcopy(THREE)
    records["gb-coh"]["ID1"]["legalStatus"] = records[GLEIF]["ID1"]["legalStatus"] = "a word no map lists"
    words = Counter()
    split(records, ORDER, BY_ID, unmapped=words)
    assert words == {"gb-coh: a word no map lists": 1, "gleif: a word no map lists": 1}
    with pytest.raises(ValueError, match="not in the registry"):
        split({"nobody": {}}, ORDER, BY_ID)


def test_the_format_and_the_split_name_lei_commons_apart_from_every_source():
    from lc_core import snapshot_v3 as v3

    assert v3.OWN not in ORDER
    with pytest.raises(FormatError):
        v3.dataset_name(v3.ENTITIES, v3.OWN, "GB")
