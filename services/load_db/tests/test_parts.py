"""Each source's part of a record in the database (lc_directory.parts), against a real Postgres (CI sets LC_TEST_PG), from
v2 and v3 of the same made-up days as the build makes them."""

import contextlib
import json
import os
import sys
from pathlib import Path

import psycopg
import pytest
from lc_core import snapshot_v3 as v3

DSN = os.environ.get("LC_TEST_PG")
pytestmark = pytest.mark.skipif(not DSN, reason="needs LC_TEST_PG (CI provides a Postgres service)")
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "packages" / "lc_publish" / "tests"))

from lc_directory import load as v2_load  # noqa: E402
from lc_directory import parts  # noqa: E402
from lc_directory.load import LoadMismatch  # noqa: E402
from lc_publish.testing import World  # noqa: E402
from v3_days import ORDER, Days  # noqa: E402

DAYS = 6


class ManyWays(World):
    """A world where, besides the usual changes, records gain and lose sources every way there is."""

    def mutate(self, size=0.02):
        super().mutate(size)
        gb, gleif, br = (self.sources[s] for s in ("gb-coh", "gleif", "br-rfb"))
        rng = self.rng
        both = sorted(set(gb) & set(gleif))
        gone, left, alone = rng.sample(both, 3)
        del gleif[gone], gb[left], gb[alone], gleif[alone]  # loses GLEIF; loses its register; ends
        single = rng.choice(sorted(set(gb) - set(gleif)))  # gains a source, its own record unchanged
        gleif[single] = {"directoryId": single, "lei": f"S{single[-14:-2]}0000AA"[:20], "legalName": f"OTHER NAME {single[-6:]}",
                         "otherNames": ["Trading As Zebra"]}
        swapped = rng.choice(sorted(set(gb) - set(gleif) - {single}))  # one source for another
        gleif[swapped] = {"directoryId": swapped, "lei": f"W{swapped[-14:-2]}0000AA"[:20], "legalName": "SWAPPED", "legalJurisdiction": "FR"}
        del gb[swapped]
        moved = rng.choice([x for x in both if x in gb and x in gleif])  # a linked record moves country
        gb[moved] = {**gb[moved], "legalJurisdiction": "IE", "legalAddress": {"country": "IE", "city": "CORK"}}
        third = rng.choice([x for x in both if x in gb and x in gleif and x not in br])
        br[third] = {"directoryId": third, "legalName": f"THIRD {third[-6:]}", "legalJurisdiction": "BR", "website": "https://a.example"}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    days = Days(tmp_path_factory.mktemp("parts"), world=ManyWays(n=200))
    days.truth = {}
    for n in range(DAYS):
        if n:
            days.world.mutate()
        days.build()
        days.publish()
        days.truth[n + 1] = days.rows()
    return days


def date(n):
    return f"2027-02-{n:02d}"


def manifest(days, which, n):
    return json.loads((days.mirror(which) / date(n) / "manifest.json").read_text())


def day(days, n, edit=None):
    m = manifest(days, "v3", n)
    if edit:
        edit(m)
    return parts.Day(m, lambda entries: (str(days.mirror("v3") / e["object"]) for e in entries))


def rows(schema="live"):
    """entities as v2's rows, {ID: row}, without the search columns."""
    names = [src for src, _, _ in v2_load.ENTITY_COLUMNS] + ["country"]
    with psycopg.connect(DSN) as conn:
        found = conn.execute(f"SELECT {', '.join(c for _, c, _ in v2_load.ENTITY_COLUMNS)}, country FROM {schema}.entities").fetchall()
    return {r[0]: dict(zip(names, r)) for r in found}


def expected(days, n):
    out = {}
    for rid, row in days.truth[n].items():
        row = {k: json.loads(v) if k in ("otherNames", "legalAddress", "headquartersAddress", "industryCodes", "labels") and v else v
               for k, v in row.items()}
        out[rid] = {**row, "sources": row["sources"].split(",")}
    return out


def check_parts(days, n):
    """The tables hold exactly the day: every linked record's parts as its sources have them, and nothing else."""
    m = manifest(days, "v3", n)
    with psycopg.connect(DSN) as conn:
        links = dict(conn.execute("SELECT directory_id, sources FROM live.links WHERE kind = 'linked'").fetchall())
        held = conn.execute("SELECT directory_id, source, legal_name, country FROM live.parts").fetchall()
        meta = parts.held(conn)
        datasets = {r[0]: r[1:] for r in conn.execute("SELECT name, records, licence_class FROM live.datasets").fetchall()}
    truth = {rid: r["sources"] for rid, r in expected(days, n).items() if len(r["sources"]) > 1}
    assert links == truth and len(truth) == m["linked"]["records"]
    assert sorted((rid, s) for rid, s, _, _ in held) == sorted((rid, s) for rid, ss in truth.items() for s in ss)
    assert meta == {"date": date(n), "snapshotRoot": m["snapshotRoot"], "stale": False}
    assert datasets == {d["header"]["dataset"]: (d["records"], d["header"]["licence"]["class"]) for d in m["datasets"] if d["records"]}


def v2_steps(days, n):
    m = manifest(days, "v2", n)
    files = lambda kind: [str(days.mirror("v2") / f["object"]) for f in m["files"] if f["kind"] == kind]  # noqa: E731
    return [(date(n), files("changes"), files("relationship-changes"), m["changes"])]


def meta(m):
    return {k: m[k] for k in ("date", "snapshotRoot", "records", "relationships", "stats")} | {"sources": []}


def load_v2(days, n=1):
    """v2's full snapshot, then its changes, up to day n."""
    m = manifest(days, "v2", 1)
    files = lambda kind: [str(days.mirror("v2") / f["object"]) for f in m["files"] if f["kind"] == kind]  # noqa: E731
    with psycopg.connect(DSN) as conn:
        conn.execute("DROP SCHEMA IF EXISTS live CASCADE")
        conn.commit()
        v2_load.load(conn, files("entities"), files("relationships"), meta(m))
        for k in range(2, n + 1):
            v2_load.load_incremental(conn, v2_steps(days, k), meta(manifest(days, "v2", k)), vacuum_after=False)


def fill(days, n, **edit):
    with psycopg.connect(DSN) as conn:
        return parts.fill(conn, [day(days, k, edit.get(f"d{k}")) for k in range(1, n + 1)])


def search(words):
    with psycopg.connect(DSN) as conn:
        return {r[0] for r in conn.execute("SELECT directory_id FROM live.entities WHERE search @@ websearch_to_tsquery('simple', %s)", [words])}


@pytest.mark.parametrize("n", [1, 3, DAYS])
def test_filled_beside_a_loaded_directory_on_any_day(built, n):
    load_v2(built, n)
    before = rows()
    got = fill(built, n)
    assert got["linked"] == manifest(built, "v3", n)["linked"]["records"] > 20
    check_parts(built, n)
    assert rows() == before == expected(built, n)  # the serving rows are as they were


def test_kept_in_step_day_by_day_with_v2(built):
    load_v2(built)
    fill(built, 1)
    for n in range(2, DAYS + 1):
        beside = parts.Beside({date(n): day(built, n)})
        with psycopg.connect(DSN) as conn:
            v2_load.load_incremental(conn, v2_steps(built, n), meta(manifest(built, "v2", n)), vacuum_after=False, beside=beside)
        assert beside.error is None
        check_parts(built, n)
        assert rows() == expected(built, n)


def tables():
    """The four tables and the search text, to compare two ways of getting to a day."""
    with psycopg.connect(DSN) as conn:
        return {name: conn.execute(f"SELECT {cols} FROM live.{name} ORDER BY 1, 2").fetchall() for name, cols in (
            ("parts", "*"), ("links", "*"), ("datasets", "*"), ("entities", "directory_id, names_text, filter_terms"))}


def test_v3_alone_gives_the_same_directory_as_v2(built):
    load_v2(built)
    fill(built, 1)
    for n in range(2, DAYS + 1):
        with psycopg.connect(DSN) as conn, conn.cursor() as cur:
            d = day(built, n)
            parts.apply_day(cur, "live", d, drive=True)
            parts._write_day(cur, "live", d.manifest)
            conn.commit()
        check_parts(built, n)
        assert rows() == expected(built, n), n
    with psycopg.connect(DSN) as conn:
        relationships = conn.execute("SELECT * FROM live.relationships ORDER BY 1").fetchall()
        terms = conn.execute("SELECT country, status_category, sources, filter_terms FROM live.entities").fetchall()
    assert all(t == v2_load._filter_terms(c, s, ss) for c, s, ss, t in terms)  # the SQL makes the same terms as the loader
    alone = {k: v for k, v in tables().items() if k != "entities"}
    load_v2(built, DAYS)
    with psycopg.connect(DSN) as conn:
        assert relationships == conn.execute("SELECT * FROM live.relationships ORDER BY 1").fetchall()
    fill(built, DAYS)
    assert alone == {k: v for k, v in tables().items() if k != "entities"}


def test_every_sources_names_are_found(built):
    load_v2(built, DAYS)
    with psycopg.connect(DSN) as conn:
        zebra = {r[0] for r in conn.execute("SELECT directory_id FROM live.entities WHERE 'gb-coh' = ANY(sources) AND 'gleif' = ANY(sources)")}
    hidden = {rid for rid in zebra if (built.truth[DAYS][rid]["otherNames"] or "").find("Zebra") < 0}
    assert hidden or zebra
    names = {rid for rid, r in built.world.sources["gleif"].items() if r["legalName"].startswith("OTHER NAME") and rid in zebra}
    assert names and not names & search("other name")  # v2 alone: the register's name hides GLEIF's
    fill(built, DAYS)
    assert names <= search("other name")


def test_a_problem_with_v3_never_stops_v2(built):
    def short(m):  # one change fewer than the files have
        d = next(d for d in m["datasets"] if d["changes"]["files"] and d["header"]["kind"] == v3.ENTITIES and d["changes"]["changed"])
        d["changes"]["changed"] -= 1

    for broken in ({}, {date(2): day(built, 2, short)}):  # v3 dropped that day; v3's files don't add up
        load_v2(built)
        fill(built, 1)
        events = []
        beside = parts.Beside(broken, events.append)
        with psycopg.connect(DSN) as conn:
            v2_load.load_incremental(conn, v2_steps(built, 2), meta(manifest(built, "v2", 2)), vacuum_after=False, beside=beside)
            assert beside.error and [e["event"] for e in events] == ["parts-stale"]
            assert parts.held(conn)["stale"]
        assert rows() == expected(built, 2)
        fill(built, 2)  # and it is mended by filling again
        check_parts(built, 2)


def test_parts_that_arent_v2s_record_are_refused(built):
    load_v2(built, 2)
    with psycopg.connect(DSN) as conn:
        rid = conn.execute("SELECT directory_id FROM live.entities WHERE cardinality(sources) > 1 LIMIT 1").fetchone()[0]
        conn.execute("UPDATE live.entities SET legal_name = 'TAMPERED' WHERE directory_id = %s", [rid])
        conn.commit()
        with pytest.raises(LoadMismatch, match="1 of .* linked records put together from their parts aren't v2's"):
            parts.fill(conn, [day(built, 1), day(built, 2)])
        conn.rollback()
        assert parts.held(conn) is None  # nothing was swapped in, and nothing is left behind
        assert not conn.execute("SELECT 1 FROM pg_namespace WHERE nspname LIKE 'fill%'").fetchone()
        with pytest.raises(LoadMismatch, match="the directory holds 2027-02-02, not 2027-02-01"):
            parts.fill(conn, [day(built, 1)])


def test_a_file_under_another_sources_licence_is_refused(built):
    load_v2(built)

    def relabel(m):
        d = next(d for d in m["datasets"] if d["header"]["dataset"] == "GB/gb-coh")
        d["header"]["licence"]["attribution"] = "somebody else"

    with pytest.raises(LoadMismatch, match="isn't its dataset's"):
        fill(built, 1, d1=relabel)


# ---- what the site reads ----

class Pool:
    @contextlib.contextmanager
    def connection(self):
        with psycopg.connect(DSN) as conn:
            yield conn


CLASS = {"gb-coh": "open-attribution", "gleif": "public-domain", "br-rfb": "provider-terms"}


@pytest.fixture
def directory(built):
    from lc_directory.pg import Directory

    load_v2(built, DAYS)
    fill(built, DAYS)
    return Directory(Pool())


def found(directory, q, **filters):
    out, page = {}, 1
    while True:
        got = directory.search(q, limit=100, page=page, **filters)
        out |= {r["directoryId"]: r for r in got["results"]}
        if len(got["results"]) < 100:
            return out
        page += 1


def test_filters_take_several_values(built, directory):
    truth = built.truth[DAYS]
    want = {i for i, r in truth.items() if r["country"] in ("GB", "BR") and ("CO" in r["legalName"].split() or "EMPRESA" in r["legalName"])}
    assert set(found(directory, "co or empresa", country="GB,BR")) == want
    assert set(found(directory, "co or empresa", country=["GB"])) | set(found(directory, "co or empresa", country="br")) == want
    assert found(directory, "co or empresa", country="GB,BR", source="br-rfb,gleif") == {
        k: r for k, r in found(directory, "co or empresa").items() if {"br-rfb", "gleif"} & set(r["sources"].split(",")) and r["country"] in ("GB", "BR")}


@pytest.mark.parametrize("licence", ["public-domain", "open-attribution", "provider-terms", "public-domain,open-attribution", "non-commercial"])
def test_the_licence_filter_finds_records_with_a_part_of_that_class(built, directory, licence):
    allowed = {s for s, c in CLASS.items() if c in licence.split(",")}
    everything = found(directory, "co or empresa or gmbh or other")
    assert set(found(directory, "co or empresa or gmbh or other", licence=licence)) == {
        k for k, r in everything.items() if allowed & set(r["sources"].split(","))}


@pytest.mark.parametrize("licence", ["public-domain", "open-attribution", "provider-terms", "public-domain,open-attribution"])
def test_strict_shows_only_what_the_chosen_licences_cover(built, directory, licence):
    """Against the sources' own records: every value shown is one an allowed source gave, and it is what the search found."""
    allowed = [s for s in ORDER if CLASS.get(s) in licence.split(",")]
    words = ("co", "empresa", "gmbh", "other", "third", "zebra", "new")
    total = 0
    for word in words:
        want = {}
        for source in reversed(allowed):  # the first allowed source that has the word is the one shown
            for rid, r in built.world.sources[source].items():
                if word in " ".join([r["legalName"], *r.get("otherNames", [])]).lower().split():
                    row = built.truth[DAYS][rid]
                    whole = set(row["sources"].split(",")) <= set(allowed)  # nothing to leave out: shown as anywhere else
                    want[rid] = (row["legalName"], row["legalStatus"]) if whole else (r["legalName"], r.get("legalStatus"))
        got = found(directory, word, licence=licence, strict=True)
        got = {k: r for k, r in got.items() if not (r["legalName"].lower().startswith(word) and k not in want)}  # found by prefix
        assert {k: (r["legalName"], r["legalStatus"]) for k, r in got.items()} == want, word
        assert all(set(r["sources"].split(",")) <= set(allowed) for r in got.values())
        total += len(want)
    assert total > 20


def test_strict_looks_up_numbers_only_in_allowed_parts(built, directory):
    rid, r = next((k, r) for k, r in sorted(built.world.sources["gleif"].items()) if k in built.world.sources["gb-coh"] and r["lei"][0] in "SWJ0")
    assert set(found(directory, r["lei"])) == {rid}
    assert found(directory, r["lei"], licence="public-domain", strict=True)[rid]["legalName"] == r["legalName"]
    assert found(directory, r["lei"], licence="open-attribution", strict=True) == {}  # only GLEIF gives the LEI


def test_a_record_as_its_sources_parts(built, directory):
    truth, several = built.truth[DAYS], 0
    for rid, row in truth.items():
        got = directory.envelope(rid)
        sources = row["sources"].split(",")
        several += len(sources) > 1
        assert list(got["parts"]) == sources
        for source, part in got["parts"].items():
            theirs = built.world.sources[source][rid]
            assert part["record"]["legalName"] == theirs["legalName"] and part["record"].get("lei") == theirs.get("lei")
            assert part["licence"]["class"] == CLASS[source] and (part["licence"]["attribution"] or source == "gleif")
        ours = json.dumps(got["lei-commons"])
        assert row["legalName"] not in ours  # pointers only: none of the sources' values
        assert [x["source"] for x in got["lei-commons"]["links"]] == sources
        preferred = got["lei-commons"]["preferred"]
        part = got["parts"][preferred.get("legalStatus", preferred["otherwise"])]
        assert part["record"].get("legalStatus") == row["legalStatus"]
    assert several > 20 and directory.envelope("NOSUCHID") is None


def test_licences_are_said_to_be_unavailable_never_guessed(built, directory):
    from lc_directory.pg import Directory, PartsNotReady

    with pytest.raises(ValueError, match="unknown licence class"):
        directory.search("co", licence="anything")
    assert "licence" in directory.search("co")["facets"]
    for change in ("UPDATE live.meta_v3 SET stale = true", "UPDATE live.meta_v3 SET stale = false, date = '2027-01-31'", "DROP TABLE live.meta_v3"):
        with psycopg.connect(DSN) as conn:
            conn.execute(change)
        old = Directory(Pool())
        assert old.search("co")["total"] and "licence" not in old.search("co")["facets"]  # everything else goes on
        with pytest.raises(PartsNotReady):
            old.search("co", licence="public-domain")
        with pytest.raises(PartsNotReady):
            old.envelope(next(iter(built.truth[DAYS])))
