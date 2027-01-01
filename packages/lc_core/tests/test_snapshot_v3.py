"""The v3 snapshot format: names, dataset headers, licence files and the manifest's checks."""

import copy
import json

import pytest
from lc_core import licence, snapshot_v3 as v3
from lc_core.snapshot_format import FormatError
from lc_core.sources import merge_order

OWN_LICENCE = {"id": "CC-BY-4.0", "name": "Creative Commons Attribution 4.0 International", "version": "4.0",
               "url": "https://creativecommons.org/licenses/by/4.0/", "stated": True, "class": "open-attribution",
               "permissions": licence.permissions_for("open-attribution"), "attribution_text": "lei-commons, CC BY 4.0",
               "verified_by": "owner", "verified_on": "2026-12-06"}
GB = {"id": "gb-coh", "publisher": "Companies House", "name": "Basic company data", "datasetUrl": "https://example.org/gb"}


def header(source_id="gb-coh", country="GB", **over):
    return v3.file_header(v3.ENTITIES, {**GB, "id": source_id}, {**licence.record(source_id), **over}, country)


@pytest.mark.parametrize("kind, source, country", [
    ("entities", "lei-commons", "GB"), ("links", "gb-coh", "GB"), ("entities", "gb-coh", "gb"), ("entities", "gb-coh", None),
    ("entities", "../x", "GB"), ("entities", "", "GB"), ("parts", "gb-coh", "GB")])
def test_a_dataset_cant_be_misnamed(kind, source, country):
    with pytest.raises(FormatError):
        v3.dataset_name(kind, source, country)


def test_files_are_numbered_from_one_and_sort_in_order():
    names = [v3.file_name("BR/br-rfb", p, 16) for p in range(16)]
    assert names[0] == "BR/br-rfb/part-0001-of-0016.parquet" and names == sorted(names)
    for part, of in ((4, 4), (-1, 4), (0, 512)):
        with pytest.raises(FormatError):
            v3.file_name("BR/br-rfb", part, of)


def test_every_production_source_gets_a_header_with_its_own_licence():
    """S2: the header says what the registry says, for every source that is in production today."""
    records = licence.records()
    for p in merge_order():
        found = v3.file_header(v3.ENTITIES, {"id": p["records_as"], "publisher": p["name"], "name": p["dataset"],
                                             "datasetUrl": p["url"]}, records[p["id"]], "XX")
        want = records[p["id"]]
        assert found["dataset"] == f"XX/{p['records_as']}" and found["source"]["name"] == p["name"]
        assert (found["licence"]["id"], found["licence"]["class"]) == (want["id"], want["class"])
        assert found["licence"]["attribution"] == want["attribution_text"]
        text = v3.licence_text(found)
        assert found["licence"]["name"] in text and p["name"] in text
        if want["attribution_text"]:
            assert want["attribution_text"] in text


def test_a_source_with_no_stated_licence_shows_the_provider_label():
    """S8."""
    unstated = [sid for sid, r in licence.records().items() if not r["stated"]]
    assert unstated
    found = header(unstated[0])
    assert found["licence"]["name"] == found["licence"]["label"] == licence.PROVIDER_LABEL
    assert licence.PROVIDER_LABEL in v3.licence_text(found) and "Licence:" not in v3.licence_text(found)


def test_the_licence_file_says_what_the_licence_asks():
    quebec = v3.licence_text(header("ca-qc-req"))
    assert "Commercial use is not allowed." in quebec and "under the same licence" in quebec
    gleif = v3.licence_text(header("gleif"))
    assert "Commercial use is not allowed." not in gleif and "under the same licence" not in gleif
    own = v3.licence_text(v3.file_header(v3.LINKS, {"id": v3.OWN, "publisher": "lei-commons"}, OWN_LICENCE, "GB"))
    assert "CC-BY-4.0" in own and "put the source's records" not in own


def test_a_source_that_allows_no_changes_is_refused():
    no_changes = {**OWN_LICENCE, "id": "CC-BY-ND-4.0", "class": "no-derivatives",
                  "permissions": licence.permissions_for("no-derivatives")}
    with pytest.raises(FormatError, match="verbatim part"):
        v3.file_header(v3.ENTITIES, GB, no_changes, "GB")


def test_the_files_metadata_is_the_header_and_nothing_that_changes_daily():
    """S3, as the phase 2 plan refines it."""
    found = header()
    assert v3.metadata(found) == v3.metadata(copy.deepcopy(found))
    assert v3.read_metadata(v3.metadata(found)) == found
    assert not {"date", "records", "bytes", "files", "sha256", "lastChanged"} & set(json.dumps(found).replace('"', " ").split())
    with pytest.raises(FormatError, match="no lei-commons header"):
        v3.read_metadata({b"other": b"{}"})


def documents(name, day="2027-01-10"):
    return [{"name": f"{name}/{title}", "object": f"{day}/{name}/{title}"} for title in v3.DOCUMENTS]


def manifest():
    """Companies House has 10 records, GLEIF 4 of them and one more; one old GLEIF ID merged."""
    def dataset(head, *counts):
        return {"header": head, "records": sum(counts), "files": [
            {"name": v3.file_name(head["dataset"], i, len(counts)), "records": n, "object": f"parts/{i:064x}.parquet"}
            for i, n in enumerate(counts)], "changes": {"files": [], "added": 0, "changed": 0, "deleted": 0},
                "lastChanged": "2027-01-10", "documents": documents(head["dataset"])}

    gleif = {"id": "gleif", "publisher": "GLEIF"}
    return {"schemaVersion": 3, "date": "2027-01-10", "kind": "full", "anchor": "2027-01-10", "base": None,
            "snapshotRoot": "sha256:0", "records": 12, "relationships": 2, "linked": {"records": 4, "parts": 8, "merged": 1},
            "datasets": [dataset(header(), 6, 4), dataset(header("gleif"), 6),
                         dataset(v3.file_header(v3.LINKS, {"id": v3.OWN}, OWN_LICENCE, "GB"), 5),
                         dataset(v3.file_header(v3.RELATIONSHIPS, gleif, licence.record("gleif")), 2)]}


def test_a_sound_manifest_passes():
    assert v3.check_manifest(manifest())["records"] == 12


def _set(path, value):
    def edit(m):
        target = m
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return edit


@pytest.mark.parametrize("edit, why", [
    (_set(["schemaVersion"], 2), "not a v3 manifest"),
    (lambda m: m.pop("linked"), "lacks linked"),
    (_set(["kind"], "changes"), "own anchor"),
    (_set(["anchor"], "2027-01-03"), "own anchor"),
    (_set(["base"], {"date": "2027-01-10", "snapshotRoot": "sha256:1"}), "base malformed"),
    (_set(["records"], 13), "aren't the manifest's 13 records"),
    (_set(["linked", "merged"], 0), "5 links"),
    (_set(["relationships"], 3), "2 relationships"),
    (_set(["datasets", 0, "records"], 9), "don't add up"),
    (_set(["datasets", 0, "header", "dataset"], "GB/gleif"), "isn't named for its header"),
    (_set(["datasets", 0, "header", "licence"], {}), "has no licence"),
    (_set(["datasets", 0, "files", 0, "name"], "GB/gleif/part-0001-of-0002.parquet"), "bad file name"),
    (_set(["datasets", 0, "files", 0, "object"], "2027-01-10/x.parquet"), "without an object"),
    (lambda m: m["datasets"].reverse(), "out of order"),
    (lambda m: m["datasets"].insert(0, m["datasets"][0]), "repeated"),
    (lambda m: m["datasets"][0]["files"].reverse(), "out of order")])
def test_a_manifest_that_doesnt_add_up_is_refused(edit, why):
    m = manifest()
    edit(m)
    with pytest.raises(FormatError, match=why):
        v3.check_manifest(m)


def _changes(m, **over):
    name = v3.change_file_name("GB/gb-coh", 0)
    m["datasets"][0]["changes"] = {"files": [{"name": name, "records": 3, "object": f"{m['date']}/{name}"}],
                                   "added": 1, "changed": 1, "deleted": 1, **over}
    return m["datasets"][0]["changes"]


def test_a_datasets_change_files_are_checked():
    m = manifest()
    _changes(m)
    assert v3.check_manifest(m)
    _changes(m, deleted=2)
    with pytest.raises(FormatError, match="add up to its changes"):
        v3.check_manifest(m)
    _changes(m)["files"][0]["object"] = "2027-01-09/GB/gb-coh/changes-0001.parquet"
    with pytest.raises(FormatError, match="bad object"):
        v3.check_manifest(m)
    _changes(m)["files"][0]["name"] = "GB/gleif/changes-0001.parquet"
    with pytest.raises(FormatError, match="bad change file name"):
        v3.check_manifest(m)
    found = _changes(m)
    found["files"] *= 2
    with pytest.raises(FormatError, match="repeated"):
        v3.check_manifest(m)


def test_an_empty_dataset_is_listed_only_on_the_day_it_was_emptied():
    m = manifest()
    empty = {**m["datasets"][0], "header": header(country="IE"), "records": 0, "files": [],
             "documents": documents("IE/gb-coh")}
    m["datasets"].insert(3, empty)
    with pytest.raises(FormatError, match="no records and no changes"):
        v3.check_manifest(m)
    name = v3.change_file_name("IE/gb-coh", 0)
    empty["changes"] = {"files": [{"name": name, "records": 1, "object": f"{m['date']}/{name}"}], "deleted": 1}
    assert v3.check_manifest(m)


def test_a_dataset_needs_its_licence_file():
    m = manifest()
    for wrong in ([], m["datasets"][0]["documents"][:1], documents("GB/gleif")):
        m["datasets"][0]["documents"] = wrong
        with pytest.raises(FormatError, match="it needs DATASET.json and LICENSE.txt"):
            v3.check_manifest(m)
    m["datasets"][0]["documents"] = documents("GB/gb-coh", "2027-01-09")  # older than its last change
    with pytest.raises(FormatError, match="bad object"):
        v3.check_manifest(m)
    m["datasets"][0] |= {"documents": documents("GB/gb-coh"), "lastChanged": "2027-01-11"}
    with pytest.raises(FormatError, match="bad lastChanged"):
        v3.check_manifest(m)


def test_a_changes_day_needs_a_base_and_an_earlier_full_snapshot():
    m = {**manifest(), "kind": "changes", "anchor": "2027-01-08"}
    with pytest.raises(FormatError, match="needs a base"):
        v3.check_manifest(m)
    m["base"] = {"date": "2027-01-09", "snapshotRoot": "sha256:1"}
    for d in m["datasets"]:
        for f in d["files"]:
            del f["object"]  # its files aren't published that day
    assert v3.check_manifest(m)
