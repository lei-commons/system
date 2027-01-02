"""Each source's part of a record in the serving database (licence pass-through, phase 3; docs repository,
04-designs/licence-completion-plan.md).

A record with one source has the same row in snapshot v3 as in v2, so ``entities`` already holds its part. Only a record in
several sources needs more, in tables beside ``entities``:

- ``parts``: one row per source of such a record, in ``entities``' columns, with that source's own values;
- ``links``: lei-commons's own rows: which sources are one record and which is preferred for each field (v3's links);
- ``datasets``: v3's datasets with their headers, so each source's licence, attribution and files;
- ``meta_v3``: the v3 day these tables hold. The site uses them only when it is also the day ``entities`` holds.

They are kept in one of two ways:

- **beside v2** (``fill``, then ``Beside`` within each day's v2 load): v2 goes on driving ``entities``, and every linked record
  put back together from its parts is compared with its row. An error here never stops v2's load: the parts are
  marked stale, the site stops using them, and they are filled again.
- **from v3 alone** (``apply_day`` with ``drive=True``): v3's changes drive ``entities`` too.

Either way a linked record's ``names_text`` holds the names every one of its sources uses, so a search finds all of them.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field

import pyarrow.parquet as pq
from lc_core import snapshot_v3 as v3
from psycopg import sql

from .load import ENTITY_COLUMNS, LIVE, STAGE_TYPES, LoadMismatch, _apply, _copy_into, _entity_rows

TABLE_NAMES = ("parts", "links", "datasets", "meta_v3")
VALUE_COLUMNS = [(src, col) for src, col, _ in ENTITY_COLUMNS if col not in ("directory_id", "sources")]
PART_COLUMNS = ["source", "directory_id"] + [c for _, c in VALUE_COLUMNS] + ["country", "names_text"]
LINK_COLUMNS = [("directoryId", "directory_id", "text"), ("country", "country", "text"), ("kind", "kind", "text"),
                ("sources", "sources", "text[]"), ("sourceRecordIds", "source_record_ids", "jsonb"),
                ("preferred", "preferred", "jsonb"), ("mergedInto", "merged_into", "text")]
TABLES = """
CREATE TABLE {s}.parts (
  source text NOT NULL, directory_id text NOT NULL, lei text, legal_name text, legal_form text, legal_jurisdiction text,
  registration_authority text, registration_number text, legal_status text, status_category text, incorporation_date text,
  dissolution_date text, record_mode text, registry_url text, website text, other_names jsonb, legal_address jsonb,
  headquarters_address jsonb, industry_codes jsonb, labels jsonb, country text NOT NULL, names_text text NOT NULL,
  PRIMARY KEY (directory_id, source)
);
CREATE TABLE {s}.links (
  directory_id text PRIMARY KEY, country text NOT NULL, kind text NOT NULL, sources text[] NOT NULL,
  source_record_ids jsonb, preferred jsonb, merged_into text
);
CREATE TABLE {s}.datasets (
  name text PRIMARY KEY, kind text NOT NULL, country text, source text NOT NULL, licence_class text NOT NULL,
  records bigint NOT NULL, bytes bigint NOT NULL, last_changed text NOT NULL, root text NOT NULL, header jsonb NOT NULL,
  files jsonb NOT NULL
);
CREATE TABLE {s}.meta_v3 (date text NOT NULL, snapshot_root text NOT NULL, records bigint, relationships bigint, linked jsonb,
  stale boolean NOT NULL DEFAULT false, loaded_at timestamptz DEFAULT now());
"""
UPSERT, REMOVE = ("add", "change"), ("change", "delete")


@dataclass
class Day:
    """A v3 day to read. ``fetch`` turns manifest file entries into local paths, one at a time, each checked against its
    SHA-256 and removed after use (load_db.job does this for v2 too)."""

    manifest: dict
    fetch: object
    _links: list = field(default=None, repr=False)

    @property
    def date(self) -> str:
        return self.manifest["date"]

    def datasets(self, kind: str) -> list:
        return [d for d in self.manifest["datasets"] if d["header"]["kind"] == kind]

    def changes(self, kind: str) -> dict:
        """What the manifest says changed in all the kind's datasets: {"add", "change", "delete"}."""
        found = [d["changes"] for d in self.datasets(kind)]
        return {op: sum(c.get(name, 0) for c in found) for op, name in
                (("add", "added"), ("change", "changed"), ("delete", "deleted"))}

    def files(self, kind: str, changed: bool):
        """(the dataset's header, a local path) of each file, its own header checked: a source's rows can't come in under
        another's licence."""
        for d in self.datasets(kind):
            for entry in d["changes"]["files"] if changed else d["files"]:
                for path in self.fetch([entry]):
                    with pq.ParquetFile(path) as file:
                        if v3.read_metadata(file.schema_arrow.metadata) != d["header"]:
                            raise LoadMismatch(f"{self.date}, {entry['name']}: the file's own header isn't its dataset's")
                        if file.metadata.num_rows != entry["records"]:
                            raise LoadMismatch(f"{self.date}, {entry['name']}: {file.metadata.num_rows} rows; "
                                               f"the manifest says {entry['records']}")
                    yield d["header"], path

    def link_rows(self, changed: bool):
        """The links' table rows, with the op first when ``changed``. A day's changes are few, and kept."""
        if changed and self._links is not None:
            return self._links
        rows = (row for _, path in self.files(v3.LINKS, changed) for row in _link_rows(path, changed))
        if not changed:
            return rows
        self._links = list(rows)
        return self._links


def _link_rows(path, with_op: bool):
    with pq.ParquetFile(path) as file:
        for batch in file.iter_batches(batch_size=20_000):
            for got in batch.to_pylist():
                row = [got[src] for src, _, _ in LINK_COLUMNS]
                row[3] = [s for s in (row[3] or "").split(",") if s]
                yield ([got["op"]] + row) if with_op else row


def _part_rows(header: dict, path, with_op=False, only=None):
    source, at = header["source"]["id"], 1 if with_op else 0
    for row in _entity_rows(path, with_op, only=only):
        values = row[at:]  # entities' columns: the ID, the values, sources; then country, names_text and filter_terms
        part = [source] + values[:len(VALUE_COLUMNS) + 1] + values[-3:-1]
        yield (row[:1] + part) if with_op else part


# ---- SQL ----

def _names(columns) -> sql.Composed:
    return sql.SQL(", ").join(map(sql.Identifier, columns))


def _q(text: str, schema: str, **more) -> sql.Composed:
    return sql.SQL(text).format(s=sql.Identifier(schema), **more)


def _term(prefix: str, value: str) -> str:
    """lc_directory.load.filter_term, in SQL; a test compares the two."""
    return f"'{prefix}=' || regexp_replace(btrim(coalesce(nullif({value}, ''), 'none')), '[^A-Za-z0-9-]+', '_', 'g')"


def _terms(country: str, status: str, sources: str) -> str:
    return (f"ARRAY[{_term('c', f'lower({country})')}, {_term('s', status)}] || "
            f"ARRAY(SELECT {_term('src', 'x')} FROM unnest({sources}) WITH ORDINALITY AS u(x, n) ORDER BY n)")


def _joined(schema: str, where: str = "") -> sql.Composed:
    """Every linked record put back together from its parts: each field from its preferred source. ``names_text`` also has the
    other sources' names."""
    fields = ", ".join(
        f"(array_agg(p.{col}) FILTER (WHERE p.source = coalesce(l.preferred ->> '{src}', l.sources[1])))[1] AS {col}"
        for src, col in VALUE_COLUMNS)
    return _q(f"""
SELECT l.directory_id, {fields}, l.sources, l.country,
       concat_ws(' | ', f.names_text, string_agg(DISTINCT p.names_text, ' | ')
                 FILTER (WHERE p.source <> l.sources[1] AND lower(p.names_text) <> lower(f.names_text))) AS names_text
FROM {{s}}.links l
JOIN {{s}}.parts f ON f.directory_id = l.directory_id AND f.source = l.sources[1]
JOIN {{s}}.parts p ON p.directory_id = l.directory_id
WHERE l.kind = 'linked' {where}
GROUP BY l.directory_id, f.names_text""", schema)


ENTITY_INSERT = ["directory_id"] + [c for _, c in VALUE_COLUMNS] + ["sources", "country", "names_text", "filter_terms"]


def _insert_joined(cur, schema: str, where: str = "") -> int:
    cur.execute(_q("INSERT INTO {s}.entities ({c}) SELECT j.*, " + _terms("j.country", "j.status_category", "j.sources") +
                   " FROM ({j}) j", schema, c=_names(ENTITY_INSERT), j=_joined(schema, where)))
    return cur.rowcount


def _one(cur, query) -> int:
    cur.execute(query)
    return cur.fetchone()[0]


def _stage(cur, day: Day, only=None) -> None:
    """The day's changed parts and links in temporary tables, checked against the manifest."""
    cur.execute("DROP TABLE IF EXISTS pg_temp.lc_parts, pg_temp.lc_links, pg_temp.lc_ids")
    cur.execute(sql.SQL("CREATE TEMP TABLE lc_parts (op text, {}) ON COMMIT DROP").format(sql.SQL(", ").join(
        sql.SQL("{} {}").format(sql.Identifier(c), sql.SQL(STAGE_TYPES.get(c, "text"))) for c in PART_COLUMNS)))
    cur.execute(sql.SQL("CREATE TEMP TABLE lc_links (op text, {}) ON COMMIT DROP").format(sql.SQL(", ").join(
        sql.SQL("{} {}").format(sql.Identifier(c), sql.SQL(t)) for _, c, t in LINK_COLUMNS)))
    _copy_into(cur, sql.Identifier("lc_parts"), ["op"] + PART_COLUMNS, (
        row for header, path in day.files(v3.ENTITIES, True) for row in _part_rows(header, path, True, only)))
    _copy_into(cur, sql.Identifier("lc_links"), ["op"] + [c for _, c, _ in LINK_COLUMNS], day.link_rows(True))
    for table, key, kind in (("lc_parts", "directory_id, source", v3.ENTITIES), ("lc_links", "directory_id", v3.LINKS)):
        cur.execute(f"SELECT op, count(*) FROM {table} GROUP BY op")
        got, want = {"add": 0, "change": 0, "delete": 0, **dict(cur.fetchall())}, day.changes(kind)
        if set(got) != set(want) or (got != want and (only is None or kind == v3.LINKS)):
            raise LoadMismatch(f"{day.date}: {kind} changes in the files {got} aren't the manifest's {want}")
        for ops in (UPSERT, REMOVE):  # one move between countries is a delete in one dataset and an add in another
            cur.execute(f"SELECT count(*) - count(DISTINCT ({key})) FROM {table} WHERE op = ANY(%s)", [list(ops)])
            if cur.fetchone()[0]:
                raise LoadMismatch(f"{day.date}: one of the {kind} changes twice in one day")
    cur.execute("CREATE TEMP TABLE lc_ids ON COMMIT DROP AS SELECT directory_id FROM lc_parts UNION SELECT directory_id FROM lc_links")
    for table in ("lc_parts", "lc_links", "lc_ids"):
        cur.execute(f"ANALYZE {table}")


def _apply_links(cur, schema: str, day: Day):
    want = day.changes(v3.LINKS)
    cur.execute(_q("DELETE FROM {s}.links l USING lc_links x WHERE x.op IN ('change', 'delete') AND l.directory_id = x.directory_id", schema))
    if cur.rowcount != want["change"] + want["delete"]:
        raise LoadMismatch(f"{day.date}: {cur.rowcount} links removed, expected {want['change'] + want['delete']}")
    columns = _names(c for _, c, _ in LINK_COLUMNS)
    cur.execute(_q("INSERT INTO {s}.links ({c}) SELECT {c} FROM lc_links WHERE op IN ('add', 'change')", schema, c=columns))


def _check_linked(cur, schema: str, what: str, where: str = ""):
    """Every linked record has exactly the parts its link names."""
    wrong = _one(cur, _q(f"""
SELECT count(*) FROM (SELECT l.directory_id FROM {{s}}.links l LEFT JOIN {{s}}.parts p ON p.directory_id = l.directory_id
  WHERE l.kind = 'linked' {where} GROUP BY l.directory_id, l.sources
  HAVING array_agg(p.source ORDER BY p.source) IS DISTINCT FROM ARRAY(SELECT x FROM unnest(l.sources) x ORDER BY x)) w""", schema))
    if wrong:
        raise LoadMismatch(f"{what}: {wrong} linked records don't have the parts their links name")


def apply_day(cur, schema: str, day: Day, drive: bool = False) -> dict:
    """Bring the parts and links from the day before to ``day``. With ``drive``, ``entities`` and ``relationships`` too; without,
    v2 does those afterwards, in the same transaction (``entities`` must still be the day before's here: a record that
    gains a second source takes its first part from there)."""
    _stage(cur, day)
    _apply_links(cur, schema, day)
    ids = "AND l.directory_id IN (SELECT directory_id FROM lc_ids)"
    cols = [c for c in PART_COLUMNS if c != "source"]
    cur.execute(_q("""
INSERT INTO {s}.parts (source, {c}) SELECT e.sources[1], {e} FROM {s}.entities e JOIN lc_ids i USING (directory_id)
JOIN {s}.links l ON l.directory_id = e.directory_id AND l.kind = 'linked'
WHERE cardinality(e.sources) = 1 AND NOT EXISTS (SELECT 1 FROM {s}.parts p WHERE p.directory_id = e.directory_id)""", schema,
                   c=_names(cols), e=sql.SQL(", ").join(sql.SQL("e.{}").format(sql.Identifier(c)) for c in cols)))
    cur.execute(_q("DELETE FROM {s}.parts p USING lc_parts x WHERE x.op IN ('change', 'delete') "
                   "AND p.directory_id = x.directory_id AND p.source = x.source", schema))
    cur.execute(_q("INSERT INTO {s}.parts ({c}) SELECT {x} FROM lc_parts x JOIN {s}.links l ON l.directory_id = x.directory_id "
                   "AND l.kind = 'linked' WHERE x.op IN ('add', 'change')", schema, c=_names(PART_COLUMNS),
                   x=sql.SQL(", ").join(sql.SQL("x.{}").format(sql.Identifier(c)) for c in PART_COLUMNS)))
    _check_linked(cur, schema, day.date, ids)
    if drive:
        _drive_entities(cur, schema, ids)
        _apply(cur, schema, "relationships", (path for _, path in day.files(v3.RELATIONSHIPS, True)), {
            f"relationships{name}": day.changes(v3.RELATIONSHIPS)[op]
            for op, name in (("add", "Added"), ("change", "Changed"), ("delete", "Deleted"))}, day.date)
    cur.execute(_q("DELETE FROM {s}.parts p USING lc_ids i WHERE p.directory_id = i.directory_id AND NOT EXISTS "
                   "(SELECT 1 FROM {s}.links l WHERE l.directory_id = p.directory_id AND l.kind = 'linked')", schema))
    return day.changes(v3.ENTITIES)


def _drive_entities(cur, schema: str, ids: str):
    """``entities``' rows of the day's records, from v3: linked ones put together, the others their one part."""
    cur.execute(_q("""
DELETE FROM {s}.entities e USING lc_ids i WHERE e.directory_id = i.directory_id AND (
  EXISTS (SELECT 1 FROM lc_parts x WHERE x.directory_id = i.directory_id)
  OR EXISTS (SELECT 1 FROM {s}.parts p WHERE p.directory_id = i.directory_id))""", schema))
    _insert_joined(cur, schema, ids)
    values = [c for c in PART_COLUMNS if c not in ("source", "country", "names_text")]
    cur.execute(_q("INSERT INTO {s}.entities ({c}) SELECT {v}, ARRAY[source], country, names_text, " +
                   _terms("country", "status_category", "ARRAY[source]") + """
FROM (SELECT {p} FROM lc_parts WHERE op IN ('add', 'change')
      UNION ALL
      SELECT {q} FROM {s}.parts q JOIN lc_ids USING (directory_id)
      WHERE NOT EXISTS (SELECT 1 FROM lc_parts x WHERE x.directory_id = q.directory_id AND x.source = q.source
                        AND x.op IN ('add', 'change'))) one
WHERE NOT EXISTS (SELECT 1 FROM {s}.links l WHERE l.directory_id = one.directory_id AND l.kind = 'linked')""", schema,
                   c=_names(ENTITY_INSERT), v=_names(values), p=_names(PART_COLUMNS),
                   q=sql.SQL(", ").join(sql.SQL("q.{}").format(sql.Identifier(c)) for c in PART_COLUMNS)))


def _write_day(cur, schema: str, manifest: dict):
    """The day these tables hold, its datasets and their licences; checked against the tables' own counts."""
    linked = manifest["linked"]
    found = {"records": _one(cur, _q("SELECT count(*) FROM {s}.links WHERE kind = 'linked'", schema)),
             "merged": _one(cur, _q("SELECT count(*) FROM {s}.links WHERE kind <> 'linked'", schema)),
             "parts": _one(cur, _q("SELECT count(*) FROM {s}.parts", schema))}
    if found != {k: linked[k] for k in found}:
        raise LoadMismatch(f"{manifest['date']}: linked records {found}, but the manifest says {linked}")
    cur.execute(_q("TRUNCATE {s}.datasets, {s}.meta_v3", schema))
    for d in manifest["datasets"]:
        h = d["header"]
        if d["records"]:
            cur.execute(_q("INSERT INTO {s}.datasets VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", schema),
                        [h["dataset"], h["kind"], h["country"], h["source"]["id"], h["licence"]["class"], d["records"],
                         sum(f.get("bytes") or 0 for f in d["files"]), d["lastChanged"], d["root"], json.dumps(h),
                         json.dumps(d["files"])])
    cur.execute(_q("INSERT INTO {s}.meta_v3 (date, snapshot_root, records, relationships, linked) VALUES (%s, %s, %s, %s, %s)", schema),
                [manifest["date"], manifest["snapshotRoot"], manifest["records"], manifest["relationships"], json.dumps(linked)])


def extend_names(cur, schema: str, where: str = "", live: str = None) -> int:
    """Give linked records' search text their other sources' names, where that adds a word. Returns the rows changed."""
    cur.execute(_q("""
UPDATE {live}.entities e SET names_text = j.names_text FROM ({j}) j WHERE e.directory_id = j.directory_id
AND strip(to_tsvector('simple', e.names_text)) <> strip(to_tsvector('simple', j.names_text))""", schema, live=sql.Identifier(live or schema),
                   j=_joined(schema, where)))
    return cur.rowcount


def _compare(cur, schema: str, what: str, where: str = "", live: str = None) -> int:
    """Linked records put back together from ``schema``'s parts must be ``entities``' rows (in ``live``, if that is another
    schema). Returns how many there are."""
    cols = [c for _, c in VALUE_COLUMNS] + ["sources", "country"]
    row = lambda t: sql.SQL(", ").join(sql.SQL(t + ".{}").format(sql.Identifier(c)) for c in cols)  # noqa: E731
    cur.execute(_q("SELECT count(*), count(*) FILTER (WHERE e.directory_id IS NULL OR ({a}) IS DISTINCT FROM ({b})) "
                   "FROM ({j}) j LEFT JOIN {live}.entities e USING (directory_id)", schema, a=row("j"), b=row("e"),
                   live=sql.Identifier(live or schema), j=_joined(schema, where)))
    total, differ = cur.fetchone()
    if differ:
        raise LoadMismatch(f"{what}: {differ} of {total} linked records put together from their parts aren't v2's")
    return total


def create(cur, schema: str):
    cur.execute(sql.SQL(TABLES).format(s=sql.Identifier(schema)))


def _grant(cur, schema: str, readers):
    for reader in readers:
        cur.execute(_q("GRANT SELECT ON {s}.parts, {s}.links, {s}.datasets, {s}.meta_v3 TO {r}", schema, r=sql.Identifier(reader)))


def held(conn, schema: str = LIVE):
    """{date, snapshotRoot, stale} of the v3 day these tables hold, or None."""
    with conn.cursor() as cur:
        return _held(cur, schema)


def _held(cur, schema: str):
    cur.execute("SELECT to_regclass(%s)", [f"{schema}.meta_v3"])
    if cur.fetchone()[0] is None:
        return None
    cur.execute(_q("SELECT date, snapshot_root, stale FROM {s}.meta_v3", schema))
    row = cur.fetchone()
    return {"date": row[0], "snapshotRoot": row[1], "stale": row[2]} if row else None


# ---- filling the tables beside a directory that is already loaded ----

KIND = [c for _, c, _ in LINK_COLUMNS].index("kind")


def _noting(rows, linked: set):
    """The same rows, with the linked records' IDs added to ``linked`` as they pass."""
    for row in rows:
        if row[KIND] == "linked":
            linked.add(row[0])
        yield row


def fill(conn, days: list, schema: str = LIVE, readers=()) -> dict:
    """Load the parts, links and datasets of ``days`` ([the full snapshot, ..., the day ``schema`` serves]) beside ``schema``'s
    tables, which go on serving throughout, and swap them in at the end. Only the records linked on some day are
    read into the database; the files of all the others are only scanned."""
    last, work = days[-1], f"fill_{secrets.token_hex(4)}"
    with conn.cursor() as cur:
        serves = _one(cur, _q("SELECT date FROM {s}.meta", schema))
        if serves != last.date:
            raise LoadMismatch(f"the directory holds {serves}, not {last.date}")
        for (stale,) in cur.execute("SELECT nspname FROM pg_namespace WHERE nspname LIKE 'fill\\_%%'").fetchall():
            cur.execute(_q("DROP SCHEMA {s} CASCADE", stale))  # left by a fill that failed part-way
        cur.execute(_q("CREATE SCHEMA {s}", work))
        create(cur, work)
        linked = set()
        _copy_into(cur, sql.SQL("{}.links").format(sql.Identifier(work)), [c for _, c, _ in LINK_COLUMNS],
                   _noting(days[0].link_rows(False), linked))
        for day in days[1:]:
            linked.update(row[1] for row in day.link_rows(True) if row[0] in UPSERT and row[1 + KIND] == "linked")
        _copy_into(cur, sql.SQL("{}.parts").format(sql.Identifier(work)), PART_COLUMNS, (
            row for header, path in days[0].files(v3.ENTITIES, False) for row in _part_rows(header, path, only=linked)))
        for day in days[1:]:
            _stage(cur, day, linked)
            _apply_links(cur, work, day)
            cur.execute(_q("DELETE FROM {s}.parts p USING lc_parts x WHERE x.op IN ('change', 'delete') "
                           "AND p.directory_id = x.directory_id AND p.source = x.source", work))
            cur.execute(_q("INSERT INTO {s}.parts ({c}) SELECT {c} FROM lc_parts WHERE op IN ('add', 'change')", work,
                           c=_names(PART_COLUMNS)))
        cur.execute(_q("DELETE FROM {s}.parts p WHERE NOT EXISTS (SELECT 1 FROM {s}.links l WHERE "
                       "l.directory_id = p.directory_id AND l.kind = 'linked')", work))
        _check_linked(cur, work, last.date)
        _write_day(cur, work, last.manifest)
        _grant(cur, work, readers)
        for table in ("parts", "links"):
            cur.execute(_q("ANALYZE {s}.{t}", work, t=sql.Identifier(table)))
    conn.commit()
    try:
        with conn.cursor() as cur:
            records = _compare(cur, work, last.date, live=schema)
            renamed = extend_names(cur, work, live=schema)
            for table in TABLE_NAMES:  # last, as the site can't read the old tables until this is committed
                cur.execute(_q("DROP TABLE IF EXISTS {s}.{t}", schema, t=sql.Identifier(table)))
                cur.execute(_q("ALTER TABLE {s}.{t} SET SCHEMA {to}", work, t=sql.Identifier(table), to=sql.Identifier(schema)))
            cur.execute(_q("DROP SCHEMA {s}", work))
        conn.commit()
    except BaseException:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(_q("DROP SCHEMA IF EXISTS {s} CASCADE", work))
        conn.commit()
        raise
    return {"date": last.date, "linked": records, "parts": last.manifest["linked"]["parts"], "namesAdded": renamed}


# ---- keeping them beside v2, day by day ----

class Beside:
    """Keeps the parts in step with v2's incremental load: ``before`` and ``after`` each day's v2 changes, in v2's own
    transaction (lc_directory.load.apply_steps). ``days`` is {date: Day}. An error here is kept in ``error``, marks the
    parts stale and leaves v2's load as it would have been."""

    def __init__(self, days: dict, log=lambda e: None):
        self.days, self.log, self.error, self.date = days, log, None, None

    def _safely(self, cur, schema, work):
        if self.error:
            return
        cur.execute("SAVEPOINT lc_beside")
        try:
            work()
            cur.execute("RELEASE SAVEPOINT lc_beside")
        except Exception as exc:
            cur.execute("ROLLBACK TO SAVEPOINT lc_beside")
            self.error = f"{type(exc).__name__}: {exc}"[:300] if isinstance(exc, (LoadMismatch, v3.FormatError)) else type(exc).__name__
            cur.execute(_q("UPDATE {s}.meta_v3 SET stale = true", schema))
            self.log({"event": "parts-stale", "date": self.date, "error": type(exc).__name__, "reason": self.error})

    def before(self, cur, schema: str, date: str):
        self.date = date

        def work():
            if date not in self.days:
                raise LoadMismatch(f"no v3 for {date}")
            held = _held(cur, schema)
            base = self.days[date].manifest.get("base") or {}
            if not held or held["stale"] or (base.get("date"), base.get("snapshotRoot")) != (held["date"], held["snapshotRoot"]):
                raise LoadMismatch(f"v3's {date} doesn't follow the day the parts hold")
            apply_day(cur, schema, self.days[date])
        self._safely(cur, schema, work)

    def after(self, cur, schema: str, date: str):
        def work():
            ids = "AND l.directory_id IN (SELECT directory_id FROM lc_ids)"
            _compare(cur, schema, date, ids)
            extend_names(cur, schema, ids)
            _write_day(cur, schema, self.days[date].manifest)
        self._safely(cur, schema, work)
