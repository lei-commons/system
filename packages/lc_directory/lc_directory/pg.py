"""Read-only queries on the serving database, with the same interface as the
site's in-memory snapshot, so the site works against either.

Every query takes parameters, never formatted strings, every result is capped,
and every connection has a statement timeout, so one heavy query can't hang
the site.

Built to stay fast at tens of millions of records (see load_db.loadtest). Each
query reads a bounded number of rows, whatever it matches:
- A search reads at most COUNT_CAP matching rows, plus the names that start
  with the query from the name index. It ranks, counts and builds its filters
  from those rows, in one pass. So a word that matches millions of records
  costs the same as one that matches a thousand. Counts above the cap are
  reported as capped.
  Filters are terms in the same word index, so a common word with a narrow
  filter ("gmbh" in GB) is one index lookup that returns only real matches.
  Values on most records are checked on rows instead (see text_match). Word searches always use the index: reading the
  table in order is fast only when matches happen to be stored early.
- Suggestions walk the name index in order and stop after a few rows.
- Relationship lists read one page from an index that is already in display order.

Filters take several values ("GB,FR"): any of them within one filter, all of the filters together. The licence filter
takes licence classes (lc_core.licence), and needs each source's part of a record (lc_directory.parts): a record
matches if any of its sources has a chosen class. With ``strict`` only those sources' parts count: a record is found
by what they say, and shown as they have it, so nothing under another licence comes along.
"""

from __future__ import annotations

import re

from lc_core import tombstone
from lc_core.attribution import credits
from psycopg.rows import dict_row

MAX_LIMIT = 100
MAX_PAGE = 100
COUNT_CAP = 1_000
PREFIX_ROWS = 100
# For a common word the index lists millions of rows; enough memory keeps that list exact.
SEARCH_SETTINGS = ("SET LOCAL enable_seqscan = off", "SET LOCAL work_mem = '64MB'")
FACET_LIMIT = 15
GRAPH_LIMIT = 40
GRAPH_PER_NODE = 60
GRAPH_MAX_EDGES = 400
ID_LIKE = re.compile(r"^[0-9A-Z]{20}$")
SCHEMA = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
CAMEL = {"directory_id": "directoryId", "legal_name": "legalName", "legal_form": "legalForm",
         "legal_jurisdiction": "legalJurisdiction", "registration_authority": "registrationAuthority",
         "registration_number": "registrationNumber", "legal_status": "legalStatus", "status_category": "statusCategory",
         "incorporation_date": "incorporationDate", "dissolution_date": "dissolutionDate", "record_mode": "recordMode",
         "registry_url": "registryUrl", "other_names": "otherNames", "legal_address": "legalAddress",
         "headquarters_address": "headquartersAddress", "industry_codes": "industryCodes"}
UPWARD = {"IS_DIRECTLY_CONSOLIDATED_BY": "direct parent", "IS_ULTIMATELY_CONSOLIDATED_BY": "ultimate parent",
          "IS_FUND-MANAGED_BY": "fund manager", "IS_SUBFUND_OF": "umbrella fund", "IS_FEEDER_TO": "master fund",
          "IS_INTERNATIONAL_BRANCH_OF": "head office"}
DOWNWARD = {"IS_DIRECTLY_CONSOLIDATED_BY": "direct subsidiary", "IS_ULTIMATELY_CONSOLIDATED_BY": "ultimately owned",
            "IS_FUND-MANAGED_BY": "managed fund", "IS_SUBFUND_OF": "sub-fund", "IS_FEEDER_TO": "feeder fund",
            "IS_INTERNATIONAL_BRANCH_OF": "branch"}
SUMMARY = ("directory_id AS \"directoryId\", legal_name AS \"legalName\", country, registration_number AS "
           "\"registrationNumber\", lei, legal_status AS \"legalStatus\", status_category AS \"statusCategory\", "
           "array_to_string(sources, ',') AS sources")
NAME_KEY = 'lower(legal_name) COLLATE "C"'  # matches the name index exactly; see lc_directory.load.INDEXES


MAX_VALUES = 40  # in one filter


class PartsNotReady(Exception):
    """The database doesn't hold each source's part of today's records, so nothing can be said by licence."""


def values(text, upper=False, width=60) -> list:
    """A filter's values: a list, or text with commas between them. No blanks or repeats."""
    found = text if isinstance(text, (list, tuple)) else (text or "").split(",")
    found = [v.strip()[:width] for v in found[:MAX_VALUES]]
    return list(dict.fromkeys(v.upper() if upper else v for v in found if v))


BROAD = 0.5  # a filter value on at least this share of records is checked on rows, not looked up


def broad_values(stats: dict, records: int) -> set:
    """(kind, value) pairs covering at least BROAD of records, from the stats each load stores."""
    if not records:
        return set()
    broad = {("status", r["value"]) for r in stats.get("byStatusCategory", [])
             if r["value"] and r["records"] >= BROAD * records}
    sources = {}
    for r in stats.get("bySources", []):
        for source in (r["value"] or "").split(","):
            sources[source] = sources.get(source, 0) + r["records"]
    return broad | {("source", s) for s, n in sources.items() if s and n >= BROAD * records}


def text_match(q: str, country="", status="", source="", broad=frozenset(), licensed=None):
    """A word search as (tsquery, its params, row conditions, their params).

    A filter can narrow a search in two ways, and each is slow where the other
    is fast (load tests, 2026-11-08):
    - As a term in the index lookup, it intersects with the words' matches
      inside the index. This is fast for a narrow value. For a value on most
      records ("active", "gleif"), it adds a list of millions of entries to
      every search.
    - As a check on the rows the words matched, it costs nothing extra for a
      broad value. For a narrow one, it may read millions of rows to find a
      few.
    So a value in ``broad`` (see broad_values) is only checked on rows. Any
    other value is also looked up in the index. Country is always looked up,
    because rows are stored grouped by country. The row check is always
    applied, because index terms are case-folded and the filter is exact.

    Several values in one filter are looked up together, unless one of them is broad. ``licensed``, if given, is (the sources
    whose licence was asked for, whether together they are broad): a second filter on sources.
    """
    from .load import filter_term

    parts, params = ["websearch_to_tsquery('simple', %s)"], [q]
    rows, row_params = "", []
    licensed, licensed_broad = licensed or (None, False)
    for kind, wanted, check, is_broad in (
            ("country", values(country, upper=True, width=2), "country = ANY(%s)", False),
            ("status", values(status), "status_category = ANY(%s)", None),
            ("source", values(source, width=40), "sources && %s", None),
            ("source", licensed, "sources && %s", licensed_broad)):
        if wanted is None or (not wanted and wanted is not licensed):
            continue
        if is_broad is None:
            is_broad = any((kind, v) in broad for v in wanted)
        if wanted and not is_broad:
            parts.append("(" + " || ".join(["quote_literal(%s)::tsquery"] * len(wanted)) + ")")
            params += [filter_term(kind, v) for v in wanted]
        rows += f" AND {check}"
        row_params.append(list(wanted))
    return "(" + " && ".join(parts) + ")", params, rows, row_params


def _facet(rows, key, many=False):
    counts = {}
    for row in rows[:COUNT_CAP]:
        found = (row[key] or "").split(",") if many or key == "sources" else [row[key]]
        for value in found:
            if value:
                counts[value] = counts.get(value, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:FACET_LIMIT]
    return [{"value": v, "records": n} for v, n in ranked]


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class Directory:
    """``pool`` is a psycopg ConnectionPool (or anything with a ``connection()`` context manager).

    ``schema`` is ``live`` for the site; the load test points the same queries at its own schema.
    """

    def __init__(self, pool, schema: str = "live", ttl: float = 60.0, clock=None):
        if not SCHEMA.match(schema):
            raise ValueError(f"not a schema name: {schema!r}")
        import time

        self._pool = pool
        self._schema = schema
        self._ttl, self._clock, self._read_at = ttl, clock or time.monotonic, None
        self._refresh()

    def _refresh(self):
        """Re-read the snapshot's figures, so a reload shows without restarting the site."""
        meta = None
        if self._one("SELECT 1 AS ok FROM information_schema.tables WHERE table_schema = %s AND table_name = 'meta'",
                     [self._schema]):
            meta = self._one("SELECT date, snapshot_root, records, relationships FROM live.meta", [])
        self._meta = {"date": meta["date"], "snapshotRoot": meta["snapshot_root"]} if meta else {}
        self._count = meta["records"] if meta else 0
        self._relationship_count = meta["relationships"] if meta else 0
        self._read_at = self._clock()
        self._broad = broad_values(self.stats() if meta else {}, self._count)
        self._licences = self._read_licences()

    def _read_licences(self):
        """{source: {"licence": its block in the datasets' headers, "records"}}, or None when the parts aren't today's."""
        if not self._one("SELECT 1 AS ok FROM information_schema.tables WHERE table_schema = %s AND table_name = 'meta_v3'",
                         [self._schema]):
            return None
        held = self._one("SELECT date, stale FROM live.meta_v3", [])
        if not held or held["stale"] or held["date"] != self._meta.get("date"):
            return None
        found = {}
        for row in self._rows("SELECT source, header, records FROM live.datasets WHERE kind = 'entities' ORDER BY name", []):
            at = found.setdefault(row["source"], {"licence": row["header"]["licence"], "about": row["header"]["source"], "records": 0})
            at["records"] += row["records"]
        return found

    @property
    def licences(self):
        self._fresh()
        return self._licences

    def _licensed(self, licence):
        """(the sources whose licence is of a chosen class, whether they hold at least BROAD of the records)."""
        wanted = values(licence)
        if not wanted:
            return None
        if self.licences is None:
            raise PartsNotReady("the licence filter isn't available today")
        from lc_core.licence import classes

        unknown = set(wanted) - set(classes())
        if unknown:
            raise ValueError(f"unknown licence class: {sorted(unknown)[0]}")
        sources = sorted(s for s, x in self.licences.items() if x["licence"]["class"] in wanted)
        return sources, sum(self.licences[s]["records"] for s in sources) >= BROAD * max(1, self.count)

    def _fresh(self):
        if self._clock() - self._read_at >= self._ttl:
            try:
                self._refresh()
            except Exception:  # keep serving the last figures if the database is briefly unavailable
                self._read_at = self._clock()

    @property
    def meta(self):
        self._fresh()
        return self._meta

    @property
    def count(self):
        self._fresh()
        return self._count

    @property
    def relationship_count(self):
        self._fresh()
        return self._relationship_count

    @property
    def broad(self):
        self._fresh()
        return self._broad

    def _rows(self, query, params, settings=()):
        """``settings`` are constant SET LOCAL statements, applied to this query only."""
        if self._schema != "live":
            query = query.replace("live.", f"{self._schema}.")
        with self._pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                for setting in settings:
                    cur.execute(setting)
                cur.execute(query, params)
                return cur.fetchall()

    def _one(self, query, params):
        rows = self._rows(query, params)
        return rows[0] if rows else None

    def search(self, q: str, country="", status="", source="", limit: int = 25, page: int = 1, licence="", strict: bool = False):
        q = (q or "").strip()[:200]
        licensed = self._licensed(licence)
        if not q:
            return {"results": [], "total": 0, "totalCapped": False, "cap": COUNT_CAP, "facets": {}}
        limit = max(1, min(int(limit), MAX_LIMIT))
        page = max(1, min(int(page), MAX_PAGE))
        filters, filter_params = [], []
        for check, wanted in (("country = ANY(%s)", values(country, upper=True, width=2)), ("status_category = ANY(%s)", values(status)),
                              ("sources && %s", values(source, width=40)), ("sources && %s", licensed and licensed[0])):
            if wanted or (licensed and wanted is licensed[0]):
                filters.append(check)
                filter_params.append(wanted)
        hide = []  # tombstones (old IDs that merged into another) only when asked for, or by their own ID
        if tombstone.CATEGORY not in values(status):
            filters.append("(status_category IS DISTINCT FROM %s OR directory_id = %s)")
            hide = [tombstone.CATEGORY, q.upper()]
            filter_params += hide
        extra = "".join(f" AND {f}" for f in filters)

        exact = bool(ID_LIKE.match(q.upper()) or (q.isalnum() and len(q) >= 6 and any(c.isdigit() for c in q)))
        if exact:
            rows = self._rows(f"SELECT {SUMMARY}, 0 AS rank FROM live.entities WHERE (directory_id = %s OR lei = %s "
                              f"OR registration_number = %s){extra} LIMIT {COUNT_CAP + 1}", [q.upper()] * 3 + filter_params)
        else:
            # The matches, at most COUNT_CAP + 1 of them, each with its rank...
            match, match_params, row_filter, row_params = text_match(q, country, status, source, self.broad, licensed)
            if hide:
                row_filter, row_params = row_filter + " AND status_category IS DISTINCT FROM %s", row_params + hide[:1]
            rows = self._rows(f"SELECT {SUMMARY}, ts_rank(search, {match}) AS rank FROM live.entities "
                              f"WHERE search @@ {match}{row_filter} LIMIT {COUNT_CAP + 1}", match_params * 2 + row_params,
                              settings=SEARCH_SETTINGS)
            # ...plus names that start with the query, so the exact company is there however common its words are.
            seen = {r["directoryId"] for r in rows}
            rows += [r for r in self._rows(f"SELECT {SUMMARY}, 1 AS rank FROM live.entities WHERE {NAME_KEY} LIKE %s{extra} "
                                           f"ORDER BY {NAME_KEY} LIMIT {PREFIX_ROWS}", [_like(q.lower()) + "%"] + filter_params)
                     if r["directoryId"] not in seen]
        capped = len(rows) > COUNT_CAP
        if licensed and strict:
            rows = self._only_licensed(rows, q, exact, licensed[0], values(country, upper=True, width=2), values(status))
        upper = q.upper()
        rows.sort(key=lambda r: (r["legalName"].upper() != upper, not r["legalName"].upper().startswith(upper),
                                 -float(r.pop("rank") or 0), r["legalName"]))
        facets = {name: _facet(rows, key) for name, key in (("country", "country"), ("status", "statusCategory"),
                                                             ("source", "sources"))}
        if self.licences is not None:
            facets["licence"] = self._licence_facet(rows)
        return {"results": rows[(page - 1) * limit: page * limit], "total": min(len(rows), COUNT_CAP), "totalCapped": capped,
                "cap": COUNT_CAP, "facets": facets}

    def _licence_facet(self, rows):
        """How many of the records have a part under each licence class."""
        known = {s: x["licence"]["class"] for s, x in self.licences.items()}
        return _facet([{"licence": ",".join(sorted({known[s] for s in r["sources"].split(",") if s in known}))} for r in rows[:COUNT_CAP]],
                      "licence", many=True)

    def _only_licensed(self, rows, q, exact, allowed, countries, statuses):
        """Strict: each record as its allowed parts have it. One with other parts too must be found by an allowed part, and
        pass the filters as that part has it; then it is shown as the first of those, and only its allowed sources are named."""
        mixed = [r["directoryId"] for r in rows if set(r["sources"].split(",")) - set(allowed)]
        if not mixed:
            return rows
        found_by = ("(p.directory_id = %(up)s OR p.lei = %(up)s OR p.registration_number = %(up)s)" if exact else
                    "(to_tsvector('simple', p.names_text) @@ websearch_to_tsquery('simple', %(q)s) OR lower(p.legal_name) LIKE %(like)s)")
        parts = self._rows(
            f"SELECT p.directory_id AS \"directoryId\", p.legal_name AS \"legalName\", p.country, p.registration_number AS "
            f"\"registrationNumber\", p.lei, p.legal_status AS \"legalStatus\", p.status_category AS \"statusCategory\", "
            f"{found_by} AS found FROM live.parts p JOIN live.links l USING (directory_id) "
            f"WHERE p.directory_id = ANY(%(ids)s) AND p.source = ANY(%(allowed)s) "
            f"ORDER BY p.directory_id, array_position(l.sources, p.source)",
            {"up": q.upper(), "q": q, "like": _like(q.lower()) + "%", "ids": mixed, "allowed": allowed})
        shown = {}
        for part in parts:
            if (part.pop("found") and (not countries or part["country"] in countries)
                    and (not statuses or part["statusCategory"] in statuses)):
                shown.setdefault(part["directoryId"], part)
        out, mixed = [], set(mixed)
        for r in rows:
            if r["directoryId"] in mixed:
                if r["directoryId"] not in shown:
                    continue
                r = {**r, **shown[r["directoryId"]], "sources": ",".join(s for s in r["sources"].split(",") if s in allowed)}
            out.append(r)
        return out

    def envelope(self, directory_id: str):
        """A record as its sources' parts, each with its licence, and lei-commons's own part, which only points to them
        (docs repository, 04-designs/licence-pass-through-design.md §4.1). None if there is no such record."""
        directory_id = directory_id.strip().upper()
        if self.licences is None:
            raise PartsNotReady("records by source aren't available today")
        whole = self._one("SELECT * FROM live.entities WHERE directory_id = %s", [directory_id])
        if not whole:
            return None
        link = self._one("SELECT * FROM live.links WHERE directory_id = %s", [directory_id])
        linked = bool(link) and link["kind"] == "linked"
        order = link["sources"] if linked else whole["sources"]
        held = {r["source"]: r for r in self._rows("SELECT * FROM live.parts WHERE directory_id = %s", [directory_id])} if linked else {
            order[0]: whole}
        out = {}
        for source in order:
            record = {CAMEL.get(k, k): v for k, v in held[source].items()
                      if v is not None and k not in ("search", "names_text", "filter_terms", "source", "sources")}
            about = self.licences[source]
            out[source] = {"source": about["about"], "licence": about["licence"], "mode": "normalised", "record": record}
        ours = {"country": whole["country"], "links": [
                    {"source": s, "sourceRecordId": ((link["source_record_ids"] or {}).get(s) if linked else None)
                     or held[s]["lei" if s == "gleif" else "registration_number"]} for s in order],
                "preferred": {"otherwise": order[0], **((link["preferred"] or {}) if linked else {})}}
        if link and link["merged_into"]:
            ours["mergedInto"] = link["merged_into"]
        return {"directoryId": directory_id, "lei-commons": ours, "parts": out}

    def suggest(self, q: str, limit: int = 8):
        q = (q or "").strip()[:100]
        if len(q) < 2:
            return []
        return self._rows("SELECT directory_id AS \"directoryId\", legal_name AS \"legalName\", country FROM live.entities "
                          f"WHERE {NAME_KEY} LIKE %s AND status_category IS DISTINCT FROM %s ORDER BY {NAME_KEY} LIMIT %s",
                          [_like(q.lower()) + "%", tombstone.CATEGORY, max(1, min(int(limit), 20))])

    def entity(self, directory_id: str):
        row = self._one("SELECT * FROM live.entities WHERE directory_id = %s", [directory_id.strip().upper()])
        if not row:
            return None
        record = {CAMEL.get(k, k): v for k, v in row.items() if v is not None and k not in ("search", "names_text")}
        record["credits"] = credits(record, self.sources())
        if tombstone.merged_into(record):  # an old ID: the record it merged into
            record["mergedInto"] = tombstone.merged_into(record)
        return record

    def sources(self) -> dict:
        """{source id: its name, licence, attribution, citation and URLs}, from the live directory's sources table."""
        if not self._one("SELECT 1 AS ok FROM information_schema.tables WHERE table_schema = 'live' AND table_name = 'sources'", []):
            return {}
        rows = self._rows("SELECT id, name, publisher, licence, licence_url AS \"licenceUrl\", dataset_url AS \"datasetUrl\", "
                          "record_url AS \"recordUrl\", attribution, citation FROM live.sources", [])
        return {r["id"]: r for r in rows}

    def relationships(self, directory_id: str):
        directory_id = directory_id.strip().upper()
        # One page from the (id, type, relationship) index first, then names for just that page.
        base = ("SELECT r.relationship_type AS \"relationshipType\", r.relationship_status AS \"relationshipStatus\", "
                "r.percentage, r.{other}_node AS \"otherLei\", r.{other}_id AS \"otherId\", e.legal_name AS \"otherName\", "
                "e.country AS \"otherCountry\" FROM (SELECT * FROM live.relationships WHERE {this}_id = %s "
                "ORDER BY relationship_type, relationship_id LIMIT %s) r "
                "LEFT JOIN live.entities e ON e.directory_id = r.{other}_id ORDER BY r.relationship_type, e.legal_name")
        up = self._rows(base.format(other="end", this="start"), [directory_id, GRAPH_LIMIT + 1])
        down = self._rows(base.format(other="start", this="end"), [directory_id, GRAPH_LIMIT + 1])
        down_total = self._one("SELECT count(*) AS n FROM live.relationships WHERE end_id = %s", [directory_id])["n"]
        for row in up:
            row["role"] = UPWARD.get(row["relationshipType"], row["relationshipType"].lower())
        for row in down:
            row["role"] = DOWNWARD.get(row["relationshipType"], row["relationshipType"].lower())
        return {"up": up[:GRAPH_LIMIT], "down": down[:GRAPH_LIMIT], "downTotal": down_total}

    def graph(self, directory_id: str, depth: int = 1, per_node: int = GRAPH_PER_NODE, max_edges: int = GRAPH_MAX_EDGES):
        directory_id = directory_id.strip().upper()
        depth = max(1, min(int(depth), 3))
        if not self._one("SELECT 1 AS ok FROM live.entities WHERE directory_id = %s", [directory_id]):
            return None
        edges, seen, frontier, visited, truncated = [], set(), [directory_id], {directory_id}, False
        for _ in range(depth):
            if not frontier or len(edges) >= max_edges:
                break
            rows = self._rows(
                "SELECT * FROM (SELECT relationship_id, start_node, end_node, start_id, end_id, relationship_type, "
                "relationship_status, percentage, row_number() OVER (PARTITION BY CASE WHEN start_id = ANY(%(f)s) "
                "THEN start_id ELSE end_id END ORDER BY relationship_type, relationship_id) AS n FROM live.relationships "
                "WHERE start_id = ANY(%(f)s) OR end_id = ANY(%(f)s)) x WHERE n <= %(p)s + 1",
                {"f": frontier, "p": per_node})
            nxt = []
            for row in rows:
                if row["n"] > per_node:
                    truncated = True
                    continue
                if row["relationship_id"] in seen:
                    continue
                if len(edges) >= max_edges:
                    truncated = True
                    break
                seen.add(row["relationship_id"])
                edges.append(row)
                for side in ("start_id", "end_id"):
                    other = row[side]
                    if other and other not in visited:
                        visited.add(other)
                        nxt.append(other)
            frontier = nxt
        known = self._rows("SELECT directory_id, lei, legal_name, country, legal_status, status_category FROM live.entities "
                           "WHERE directory_id = ANY(%s)", [sorted(visited)])
        nodes = {k["directory_id"]: {"id": k["directory_id"], "lei": k["lei"], "name": k["legal_name"], "country": k["country"],
                                     "status": k["legal_status"], "statusCategory": k["status_category"],
                                     "inDirectory": True} for k in known}
        out = []
        for row in edges:
            ends = []
            for side, lei in (("start_id", row["start_node"]), ("end_id", row["end_node"])):
                node_id = row[side] or f"LEI:{lei}"
                nodes.setdefault(node_id, {"id": node_id, "lei": lei, "name": None, "country": None, "status": None,
                                           "statusCategory": None, "inDirectory": False})
                ends.append(node_id)
            out.append({"id": row["relationship_id"], "source": ends[0], "target": ends[1], "type": row["relationship_type"],
                        "status": row["relationship_status"], "percentage": row["percentage"]})
        return {"focus": directory_id, "nodes": list(nodes.values()), "edges": out, "truncated": truncated}

    def stats(self):
        meta = self._one("SELECT stats FROM live.meta", [])
        stats = (meta or {}).get("stats") or {}
        return {"snapshot": self.meta, "records": self.count, "relationships": self.relationship_count,
                "byCountry": stats.get("byCountry", []), "bySources": stats.get("bySources", []),
                "byStatus": stats.get("byStatus", []), "byStatusCategory": stats.get("byStatusCategory", []),
                "relationshipTypes": stats.get("relationshipTypes", [])}


def token_pool(host: str, dbname: str, user: str, min_size: int = 1, max_size: int = 8):
    """A pool that signs in with the service's own Google identity (IAM database authentication).

    Each new connection gets a fresh OAuth token as its password, and connections
    are recycled well inside the token's hour, so nothing holds a stale credential.
    """
    import google.auth
    import psycopg
    from google.auth.transport.requests import Request
    from psycopg_pool import ConnectionPool

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/sqlservice.login"])

    class TokenConnection(psycopg.Connection):
        @classmethod
        def connect(cls, conninfo="", **kwargs):
            if not credentials.valid:
                credentials.refresh(Request())
            return super().connect(conninfo, password=credentials.token, **kwargs)

    conninfo = f"host={host} dbname={dbname} user={user} sslmode=require options='-c statement_timeout=5000'"
    return ConnectionPool(conninfo, connection_class=TokenConnection, min_size=min_size, max_size=max_size,
                          max_lifetime=1800, open=True)
