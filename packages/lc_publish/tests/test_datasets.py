"""The v3 writer: datasets by country and source with their licences, changes per dataset, and the same records as v2."""

import copy
import json
from collections import defaultdict
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest
from lc_core import licence, snapshot_v3 as v3, tombstone
from lc_core.publishing import load
from lc_core.snapshot_format import FormatError

from lc_publish import datasets as ds
from lc_publish.merkle import leaf, root
from lc_publish.shards import shard_of
from lc_publish.snapshot import (STATE_FILES, StateReader, build as build_v2, entity_row, merge, relationship_row, sha256_file,
                                 sources)
from lc_publish.split import join
from lc_publish.testing import World, did

SETTINGS = load().snapshots
SHARDS = 16
REGISTERED = sources()
ORDER, BY_ID = [s["id"] for s in REGISTERED], {s["id"]: s for s in REGISTERED}
OWN = ({"id": v3.OWN, "publisher": "lei-commons", "name": "Links between sources' records"},
       {"id": "CC-BY-4.0", "name": "Creative Commons Attribution 4.0 International", "version": "4.0",
        "url": "https://creativecommons.org/licenses/by/4.0/", "stated": True, "class": "open-attribution",
        "permissions": licence.permissions_for("open-attribution"), "attribution_text": "lei-commons, CC BY 4.0",
        "verified_by": "owner", "verified_on": "2026-12-06"})


def by_shard(records, n):
    return {k: v for k, v in records.items() if shard_of(k) % SHARDS == n}


class Days:
    """Builds v2 and v3 of each day side by side, each against its own day before."""

    def __init__(self, tmp_path, world=None, settings=SETTINGS, terms=None):
        self.tmp, self.world, self.settings = tmp_path, world or World(n=200), settings
        self.terms, self.v2, self.v3, self.day = terms or ds.terms(), None, None, 0
        self.read = {}  # {object: local path}, as the bucket would hold them

    def out(self, which, day=None):
        return self.tmp / f"{which}-{day or self.day}"

    def build(self, decided=None, name=None, fresh=False, **plan):
        """One more day, or today again into another folder (``name``)."""
        if not name:
            self.day += 1
            self.before = (self.v2, self.v3)
        date, (v2, v3_before) = f"2027-02-{self.day:02d}", self.before
        if fresh:
            v3_before = None
        v2_state = {k: StateReader(self.out("v2", self.day - 1) / "state" / f) for k, f in STATE_FILES.items()} if v2 else None
        if not name:
            self.v2 = build_v2(copy.deepcopy(self.world.sources), self.out("v2"), date, settings=self.settings, previous=v2,
                               state=v2_state, relationships=self.world.relationships, shards=SHARDS)
        decided = decided or ds.plan(date, v3_before, self.settings, v2=self.v2, shards=SHARDS, **plan)
        state = ds.State(self.out("v3", self.day - 1) / "state", v3_before, v2["snapshotRoot"]) if decided["base"] else None
        leis = {r["lei"]: d for d, r in self.rows().items() if r["lei"]}
        rels = self.world.relationships
        out = self.tmp / name if name else self.out("v3")
        m = ds.build({sid: (lambda n, r=r: copy.deepcopy(by_shard(r, n))) for sid, r in self.world.sources.items()}, out, date,
                     decided, settings=self.settings, terms=self.terms, own=OWN, v2_root=self.v2["snapshotRoot"],
                     previous=v3_before, state=state, v2_state=v2_state if state else None, shards=SHARDS, relationships=(
                         "gleif", lambda n: [relationship_row(k, v, leis) for k, v in sorted(by_shard(rels, n).items())]))
        if not name:
            self.v3 = m
            for d in m["datasets"]:
                for f in d["files"]:
                    if "object" in f:
                        self.read[f["object"]] = out / "parts" / f["name"]
                for f in d["changes"]["files"]:
                    self.read[f["object"]] = out / "day" / f["name"]
        return m

    def rows(self):
        """v2's rows today, {ID: row}."""
        return {d: entity_row(r, BY_ID) for d, r in merge(copy.deepcopy(self.world.sources), ORDER).items()}


def rows_of(path):
    return pq.read_table(path).to_pylist()


def published(out, m):
    """{dataset: its rows} of a full day."""
    return {d["header"]["dataset"]: [r for f in d["files"] for r in rows_of(out / "parts" / f["name"])] for d in m["datasets"]}


def dataset_root(rows, key="directoryId"):
    """The root as the module's docstring says to compute it, from nothing but the rows."""
    shards = defaultdict(list)
    for r in rows:
        shards[shard_of(r[key]) % SHARDS].append(r)
    return root([leaf({"shard": n, "root": root([leaf(r) for r in sorted(shards[n], key=lambda r: r[key])])}) for n in sorted(shards)])


def check_same_as_v2(days, held):
    """Every entity of ``held`` ({dataset: rows}), put back together from its parts and link, is v2's row."""
    parts, links = defaultdict(dict), {}
    for name, rows in held.items():
        for r in rows:
            if name.endswith("/" + v3.OWN):
                links[r["directoryId"]] = r
            elif not name.startswith("relationships/"):
                assert name == f"{r['country']}/{r['sources']}"
                parts[r["directoryId"]][r["sources"]] = r
    assert {d: join(links.get(d), p) for d, p in parts.items()} == days.rows()
    return links


def key_of(name):
    return "relationshipId" if name.startswith("relationships/") else "directoryId"


def test_the_first_day_is_a_full_snapshot_by_country_and_source(tmp_path):
    """S1, S6, and every record as v2 has it."""
    days = Days(tmp_path)
    m = days.build()
    assert (m["kind"], m["base"], m["anchor"], m["why"]) == ("full", None, m["date"], "the first v3 snapshot")
    names = [d["header"]["dataset"] for d in m["datasets"]]
    assert names == ["BR/br-rfb", "DE/gleif", "GB/gb-coh", "GB/gleif", "GB/lei-commons", "relationships/gleif"]
    links = check_same_as_v2(days, published(days.out("v3"), m))
    assert m["records"] == days.v2["records"] and m["linked"]["records"] == days.v2["inMoreThanOneSource"] == len(links)
    assert m["relationships"] == days.v2["relationships"] and m["recordsPerSource"] == days.v2["recordsPerSource"]
    assert not any(d["changes"]["files"] for d in m["datasets"])
    files = {str(p.relative_to(days.out("v3") / "parts")) for p in (days.out("v3") / "parts").rglob("*.parquet")}
    assert files == {f["name"] for d in m["datasets"] for f in d["files"]}


def test_every_dataset_says_whose_it_is_and_under_what_licence(tmp_path):
    """S2 and S3: DATASET.json and the files' own metadata have the licence record; LICENSE.txt is beside them."""
    days = Days(tmp_path)
    m, records = days.build(), licence.records()
    for d in m["datasets"]:
        header, folder = d["header"], days.out("v3") / "day" / d["header"]["dataset"]
        about = json.loads((folder / "DATASET.json").read_text())
        assert {k: about[k] for k in header} == header
        assert (about["date"], about["records"], about["root"], about["lastChanged"]) == (m["date"], d["records"], d["root"], m["date"])
        assert about["bytes"] == sum(f["bytes"] for f in d["files"])
        assert (folder / "LICENSE.txt").read_text() == v3.licence_text(header)
        for f in d["files"]:
            path = days.out("v3") / "parts" / f["name"]
            assert v3.read_metadata(pq.read_schema(path).metadata) == header
            assert f["sha256"] == sha256_file(path) and f["object"] == f"parts/{f['sha256'][7:]}.parquet"
    for name, registry_id in {"GB/gb-coh": "gb-coh", "BR/br-rfb": "br-rfb-cnpj", "GB/gleif": "gleif"}.items():
        found = next(d for d in m["datasets"] if d["header"]["dataset"] == name)["header"]["licence"]
        assert (found["id"], found["class"]) == (records[registry_id]["id"], records[registry_id]["class"])
    text = (days.out("v3") / "NOTICE.txt").read_text()
    for sid in ("gb-coh", "br-rfb", "gleif"):
        assert (days.terms[sid][1]["attribution_text"] or days.terms[sid][0]["name"]) in text
    assert OWN[1]["attribution_text"] in text


def test_the_roots_can_be_computed_from_the_files_alone(tmp_path):
    """S4."""
    days = Days(tmp_path)
    m = days.build()
    held = published(days.out("v3"), m)
    for d in m["datasets"]:
        name = d["header"]["dataset"]
        assert d["root"] == dataset_root(held[name], key_of(name))
    assert m["snapshotRoot"] == root([leaf({"dataset": n, "root": dataset_root(held[n], key_of(n))}) for n in sorted(held)])


def test_a_datasets_root_doesnt_depend_on_its_number_of_files(tmp_path):
    days = Days(tmp_path)
    one = days.build()
    four = days.build(decided={"kind": "full", "why": "test", "base": None, "layout": {"GB/gb-coh": 4}}, name="four")
    assert four["snapshotRoot"] == one["snapshotRoot"]
    d = next(d for d in four["datasets"] if d["header"]["dataset"] == "GB/gb-coh")
    assert [f["name"] for f in d["files"]] == [v3.file_name("GB/gb-coh", i, 4) for i in range(4)]
    for i, f in enumerate(d["files"]):
        rows = rows_of(tmp_path / "four" / "parts" / f["name"])
        assert {shard_of(r["directoryId"]) % SHARDS % 4 for r in rows} == {i} and f["root"] == dataset_root(rows)
    assert published(tmp_path / "four", four)["GB/gb-coh"] != [] and four["layout"]["datasets"]["GB/gb-coh"] == 4


def test_changes_days_rebuild_every_dataset_to_its_root(tmp_path):
    """S5: the full snapshot plus each day's change files gives each dataset as it is that day, and v2's records."""
    days = Days(tmp_path)
    first = days.build()
    held = {name: {r[key_of(name)]: r for r in rows} for name, rows in published(days.out("v3"), first).items()}
    kinds = []
    for _ in range(8):
        days.world.mutate(size=0.03)
        m = days.build()
        kinds.append(m["kind"])
        for d in m["datasets"]:
            name, counted = d["header"]["dataset"], {"add": 0, "change": 0, "delete": 0}
            mine, key = held.setdefault(name, {}), key_of(name)
            for f in d["changes"]["files"]:
                assert v3.read_metadata(pq.read_schema(days.read[f["object"]]).metadata) == d["header"]
                for r in rows_of(days.read[f["object"]]):
                    op, rid = r.pop("op"), r[key]
                    assert (rid in mine) == (op != "add"), (name, op, rid)
                    counted[op] += 1
                    if op == "delete":
                        del mine[rid]
                    else:
                        assert mine.get(rid) != r
                        mine[rid] = r
            assert [counted[op] for op in ("add", "change", "delete")] == [d["changes"][k] for k in ("added", "changed", "deleted")]
            assert d["root"] == dataset_root(mine.values(), key) and d["records"] == len(mine)
        listed = {d["header"]["dataset"] for d in m["datasets"]}
        assert all(not rows for name, rows in held.items() if name not in listed)
        check_same_as_v2(days, {name: rows.values() for name, rows in held.items()})
        if m["kind"] == "changes":
            assert not list((days.out("v3") / "parts").rglob("*")) and m["anchor"] == days.v3["anchor"]
        else:  # its files hold the same as the chain of changes
            assert {n: {r[key_of(n)]: r for r in rows} for n, rows in published(days.out("v3"), m).items()} == {
                n: rows for n, rows in held.items() if rows}
    assert kinds == ["changes"] * 6 + ["full", "changes"]  # every 7 days


def test_an_unchanged_dataset_says_when_it_last_changed(tmp_path):
    days = Days(tmp_path)
    first = days.build()
    rid = did(1)
    days.world.sources["gb-coh"][rid] = {**days.world.sources["gb-coh"][rid], "legalName": "RENAMED"}
    m = days.build()
    changed = {d["header"]["dataset"] for d in m["datasets"] if d["lastChanged"] == m["date"]}
    assert changed == {"GB/gb-coh"} and {d["lastChanged"] for d in m["datasets"]} == {first["date"], m["date"]}
    folders = {str(p.parent.relative_to(days.out("v3") / "day")) for p in (days.out("v3") / "day").rglob("DATASET.json")}
    assert folders == changed  # headers are published again only for what changed


def test_new_terms_are_published_that_day_though_no_record_changed(tmp_path):
    days = Days(tmp_path)
    days.build()
    who, record = days.terms["gb-coh"]
    days.terms = {**days.terms, "gb-coh": (who, {**record, "attribution_text": "A new credit line"})}
    m = days.build()
    d = next(d for d in m["datasets"] if d["header"]["dataset"] == "GB/gb-coh")
    assert d["lastChanged"] == m["date"] and not d["changes"]["files"]
    assert "A new credit line" in (days.out("v3") / "day" / "GB/gb-coh" / "LICENSE.txt").read_text()


def test_a_dataset_that_empties_is_listed_once_with_its_deletions(tmp_path):
    days = Days(tmp_path)
    days.world.sources["gleif"]["LONE"] = {"directoryId": "LONE", "lei": "L" * 20, "legalName": "LONE", "legalJurisdiction": "MT"}
    days.build()
    del days.world.sources["gleif"]["LONE"]
    m = days.build()
    d = next(d for d in m["datasets"] if d["header"]["dataset"] == "MT/gleif")
    assert (d["records"], d["files"], d["changes"]["deleted"]) == (0, [], 1)
    after = days.build()
    assert "MT/gleif" not in {d["header"]["dataset"] for d in after["datasets"]}
    assert after["snapshotRoot"] == m["snapshotRoot"]  # nothing changed: an empty dataset isn't in the root


def test_an_entity_moving_between_one_part_and_several(tmp_path):
    """The state's two files hand over: joined by a second source, left by the first, and merged into another ID."""
    days = Days(tmp_path)
    uk = days.world.sources["gb-coh"]
    gleif = days.world.sources["gleif"]
    joined, leaves = did(1), did(4)  # in one source; in two
    days.build()

    def changes(m):
        return {d["header"]["dataset"]: tuple(d["changes"][k] for k in ("added", "changed", "deleted")) for d in m["datasets"]
                if d["changes"]["files"]}

    gleif[joined] = {"directoryId": joined, "lei": "J" * 20, "legalName": "JOINED", "legalJurisdiction": "GB"}
    assert changes(days.build()) == {"GB/gleif": (1, 0, 0), "GB/lei-commons": (1, 0, 0)}  # the UK part isn't touched
    del uk[leaves]
    assert changes(days.build()) == {"GB/gb-coh": (0, 0, 1), "GB/lei-commons": (0, 0, 1)}
    gleif[leaves] = tombstone.make({**gleif[leaves], "registrationNumber": "1"}, joined)
    got = changes(days.build())
    assert got["GB/gleif"] == (0, 1, 0) and got["GB/lei-commons"] == (1, 0, 0)
    assert days.v3["linked"]["merged"] == 1 and changes(days.build()) == {}


def test_change_files_and_part_files_are_cut_to_size(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "ROW_GROUP_MIN", 50)
    settings = SimpleNamespace(**{**{k: getattr(SETTINGS, k) for k in (
        "full_every_days", "part_target_records", "change_file_max_rows", "full_when_changes_exceed")},
        "part_target_records": 60, "change_file_max_rows": 7})
    days = Days(tmp_path, settings=settings)
    m = days.build()
    gb = next(d for d in m["datasets"] if d["header"]["dataset"] == "GB/gb-coh")
    assert len(gb["files"]) == 4 and gb["records"] == 200  # the layout comes from v2's counts on the first day
    for rid in sorted(days.world.sources["gb-coh"])[:20]:
        days.world.sources["gb-coh"][rid]["legalName"] += " Y"
    gb = next(d for d in days.build()["datasets"] if d["header"]["dataset"] == "GB/gb-coh")
    assert [f["records"] for f in gb["changes"]["files"]] == [7, 7, 6]
    assert sum(len(rows_of(days.read[f["object"]])) for f in gb["changes"]["files"]) == 20


def test_the_same_day_gives_the_same_bytes(tmp_path):
    days = Days(tmp_path)
    days.build()
    days.world.mutate()
    days.build()
    days.build(name="again")

    def files(out):
        return {str(p.relative_to(out)): p.read_bytes() for p in out.rglob("*") if p.is_file()}

    assert files(days.out("v3")) == files(tmp_path / "again")


def test_a_source_that_allows_no_changes_or_has_no_licence_stops_the_day(tmp_path):
    terms = ds.terms()
    who, record = terms["gb-coh"]
    no_changes = {**record, "class": "no-derivatives", "permissions": licence.permissions_for("no-derivatives")}
    with pytest.raises(FormatError, match="verbatim part"):
        Days(tmp_path / "a", terms={**terms, "gb-coh": (who, no_changes)}).build()
    with pytest.raises(FormatError, match="no licence record"):
        Days(tmp_path / "b", terms={k: t for k, t in terms.items() if k != "gleif"}).build()
    assert not (tmp_path / "b" / "v3-1" / "manifest.json").exists()


def test_a_state_that_doesnt_belong_is_refused(tmp_path):
    days = Days(tmp_path)
    m = days.build()
    state, v2_root = days.out("v3") / "state", days.v2["snapshotRoot"]
    good = ds.State(state, m, v2_root)
    with pytest.raises(ds.StateError, match="another v2 state"):
        ds.State(state, m, "sha256:" + "0" * 64)
    with pytest.raises(ds.StateError, match="isn't that of"):
        ds.State(state, {**m, "snapshotRoot": "sha256:" + "0" * 64}, v2_root)
    with pytest.raises(ds.StateError, match="no readable"):
        ds.State(tmp_path, m, v2_root)
    v2_shard = StateReader(days.out("v2") / "state" / "entities.parquet").shard(3)
    assert sum(len(ids) for ids in good.shard(3, dict(v2_shard)).values()) >= len(v2_shard)
    v2_shard.pop(next(iter(v2_shard)))
    with pytest.raises(ds.StateError, match="entities in the v3 state"):
        good.shard(3, v2_shard)
    (state / "several.parquet").write_bytes(b"damaged")
    with pytest.raises(ds.StateError, match="missing or damaged"):
        ds.State(state, m, v2_root)


def test_the_plan_keeps_v3s_full_snapshot_off_v2s_day(tmp_path):
    days = Days(tmp_path)
    m = days.build()  # 2027-02-01

    def kind(date, previous=m, **kw):
        found = ds.plan(date, previous, SETTINGS, shards=SHARDS, **kw)
        return found and found["kind"]

    assert ds.plan("2027-02-01", None, SETTINGS, v2=days.v2, v2_writes_parts=True) is None  # the first one waits too
    assert kind("2027-02-02") == kind("2027-02-07") == "changes" and kind("2027-02-08") == "full"
    assert kind("2027-02-08", v2_writes_parts=True) == "changes" and kind("2027-02-15", v2_writes_parts=True) == "full"
    assert kind("2027-02-02", force_full="no state") == "full"
    assert ds.plan("2027-02-02", m, SETTINGS, force_full="no state", shards=SHARDS)["base"] is None
    assert ds.plan("2027-02-02", m, SETTINGS, shards=SHARDS * 2)["why"] == "the shard count changed"


def test_shards_out_of_order_and_a_missing_shard_are_refused(tmp_path):
    decided = {"kind": "full", "why": "test", "base": None, "layout": {}}

    def writer():
        return ds.Writer(tmp_path, "2027-02-01", decided, settings=SETTINGS, terms=ds.terms(), own=OWN, shards=2)

    empty = [ds.shard_datasets(n, ds.Split(), None, True) for n in range(2)]
    with writer() as w, pytest.raises(ValueError, match="shard 1 after shard -1"):
        w.add(empty[1])
    with writer() as w:
        w.add(empty[0])
        with pytest.raises(ValueError, match="only 1 of 2 shards"):
            w.finish("sha256:0")


def test_relationships_that_stop_are_deleted(tmp_path):
    days = Days(tmp_path)
    days.build()
    held, days.world.relationships = len(days.world.relationships), {}
    d = next(d for d in days.build()["datasets"] if d["header"]["dataset"] == "relationships/gleif")
    assert (d["records"], d["changes"]["deleted"]) == (0, held)
