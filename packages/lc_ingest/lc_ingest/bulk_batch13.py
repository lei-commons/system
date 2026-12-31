"""Batch 13 (built 2026-12-27), on trial first (docs/source-trials.md): Romania's trade register, Slovakia's register of
legal persons and Virginia's business entities.

None of the three publishers' files could be read while building (the session never downloads), so every layout here
is an assumption the first trial run checks. Each reader fails loudly and usefully: a missing column or key stops the
run with the names the file has (CSV header names, ZIP member names, JSON key paths), never a value, both in the error
and in a ``layout-unexpected`` event (the error is cut short in the run's log; the event isn't). A first line that looks
like data rather than a header (a file without one) is described, never shown: it could hold a person's name.

- Romania (Oficiul Național al Registrului Comerțului, open data on data.gov.ro, CC BY 4.0 as the registry records it,
  to confirm): the snapshot datasets "Firme înregistrate la Registrul Comerțului până la data de DD.MM.YYYY", found
  through data.gov.ro's catalogue (the newest by the date in its title). Three of its files are read: OD_FIRME (the
  firms), OD_STARE_FIRMA (each firm's status codes) and N_STARE_FIRMA (the codes' names); the legal representatives'
  file is never fetched. They are joined as they are fetched (``ro_fetch``), and natural persons are dropped there,
  before anything is written: PFA, II and IF (authorised natural persons, individual and family enterprises, about
  half of the register's 2.75M rows), whose registration numbers start with F. Of the registered office, the street,
  number, building, town, county and postcode are kept; the staircase, floor and flat and the free-text completion
  are never read. Minted under RO-ONRC with the registration number (J40/1234/2005). No GLEIF code is confirmed.
- Slovakia (Register právnických osôb, podnikateľov a orgánov verejnej moci, the Statistical Office's RPO, CC BY 4.0):
  the monthly full snapshot (batch-init/init_<date>_<nnn>.json.gz, several parts) on the RPO's S3-compatible object
  storage, found by listing it. Each part is streamed (never whole in memory) and each entity is cut down as it is
  read to the fields kept (``SK_KEEP``): statutory bodies, stakeholders and every other person-bearing field are
  never written. Sole traders and other natural persons (legal forms 101-108, or a form naming a natural person,
  farmer or liberal profession) are dropped there, as is an entity without a legal form. Minted under SK-RPO with the
  IČO (8 digits). The bucket's name is not confirmed: pipeline.api.bucket overrides the default. The snapshot holds
  more than one entry for some IČOs: one is kept by rule (``sk_rank``: one the mapper takes, then a current one, then
  the latest established), and the others are skipped with that reason, rather than the screen keeping the first.
- United States, Virginia (State Corporation Commission, public records, no licence stated): the business entity
  datasets the SCC publishes on the Virginia Open Data Portal (data.virginia.gov), found through its catalogue: the
  corporation, LLC, limited partnership and business trust files, CSV or XLSX. The officers, mergers, amendments, liens,
  reserved names and PSA datasets, and general partnerships (usually people), are never fetched. Columns are read by
  name, with or without the file's own prefix (Corp-ID, LLC-Name); registered agents' columns (RA-...) never match.
  The files are refreshed now and then (last in March 2026), so each record has an as-of label with its file's date.
  Minted under US-VA-SCC; legalJurisdiction US-VA for a Virginia entity, else the state or country it was formed in
  (and then no incorporation date: the file's date is when it registered in Virginia). A number on several rows of
  one dataset is one entity: the fullest row is kept (``va_rank``) and the rest skipped with that reason. A number
  found in two datasets is kept in both and counted (``va-repeats``), with the shapes of the address's state column.
"""

from __future__ import annotations

import codecs
import csv
import gzip
import io
import json
import os
import re
import sys
import tempfile
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date, timedelta

from lc_core.directory_id import mint
from lc_core.fetch import FetchError

from .bulk import Profile, _clean, _unquote
from .bulk_batch3 import XLSX_MAX_ROWS, _address, _dmy, xlsx_rows, xlsx_sheet_count
from .bulk_batch10 import _event, _settings
from .gleif import Skip
from .countries import country_code
from .socrata import US_NAMES, us_address, us_jurisdiction

DELIMITERS = ("^", ";", ",", "|", "\t")
VALUE_LIKE = re.compile(r"\d{3,}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|@")
JSON_KEY = re.compile(r"[A-Za-z_@$][\w@$\-]{0,40}")


# ---- failing loudly: names only, never values ----

def _layout(source: str, what: str, missing, found) -> ValueError:
    """The error for a file whose layout isn't the expected one, and a ``layout-unexpected`` event with everything the
    error may be cut short of. ``found`` is names only (header names, member names, key paths)."""
    _event({"event": "layout-unexpected", "source": source, "what": what, "missing": missing, "found": found})
    return ValueError(f"{what} has {found}, and no {missing}")


def _header_names(cells) -> list | str:
    """A header's names, to show; a first line that looks like data (a file without a header) is described instead."""
    cells = [_clean(c).lstrip("﻿") for c in cells]
    if any(VALUE_LIKE.search(c) or len(c) > 60 for c in cells):
        return f"<a first line of {len(cells)} fields that looks like data, not a header: not shown>"
    return [c[:40] for c in cells[:80]]


def _key_paths(value, prefix: str = "", depth: int = 3, out: set = None) -> set:
    """The key paths of a JSON value (``addresses[].municipality.value``), to ``depth``: names only. A key that doesn't
    look like a field name (it could be a value used as a key) is counted, not shown."""
    out = set() if out is None else out
    if isinstance(value, dict):
        odd = 0
        for k, v in value.items():
            if not JSON_KEY.fullmatch(str(k)):
                odd += 1
                continue
            path = f"{prefix}.{k}" if prefix else str(k)
            out.add(path)
            if depth > 1:
                _key_paths(v, path, depth - 1, out)
        if odd:
            out.add(f"{prefix or '<top>'}: {odd} keys that aren't field names")
    elif isinstance(value, list):
        for v in value[:3]:
            _key_paths(v, prefix + "[]", depth, out)
    return out


def _ascii(text) -> str:
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()


def _norm(name) -> str:
    """A column or file name compared loosely: no accents, case, spaces or punctuation."""
    return re.sub(r"[^a-z0-9]", "", _ascii(name).lstrip("﻿").casefold())


class Fields:
    """Columns found by any of the names each may have (compared loosely, ``_norm``), optionally after one of the
    file's own prefixes (``Corp-ID`` is ``ID``). ``required`` must all be found."""

    def __init__(self, required: dict, optional: dict = None, prefixes: tuple = ()):
        self.required, self.optional, self.prefixes = required, optional or {}, prefixes

    def _keys(self, name) -> set:
        key = _norm(name)
        return {key} | {key[len(p):] for p in self.prefixes if key.startswith(p) and len(key) > len(p)}

    def resolve(self, header, what: str, source: str) -> dict:
        keys = [self._keys(h) for h in header]
        found, missing = {}, []
        for field, names in {**self.required, **self.optional}.items():
            wanted = [_norm(n) for n in names]
            at = next((i for n in wanted for i, k in enumerate(keys) if n in k), None)
            if at is not None:
                found[field] = at
            elif field in self.required:
                missing.append(field)
        if missing:
            raise _layout(source, what, f"column for {missing} (looked for {[self.required[m] for m in missing]})",
                          _header_names(header))
        return found


def _lines(binary_file):
    """Text lines of a binary file, each decoded as UTF-8 or, failing that, as cp1252 (files whose encoding varies
    from line to line)."""
    for n, raw in enumerate(binary_file):
        if n == 0:
            raw = raw.removeprefix(codecs.BOM_UTF8)
        try:
            yield raw.decode("utf-8")
        except UnicodeDecodeError:
            yield raw.decode("cp1252", errors="replace")


def _csv_rows(binary_file, fields: Fields, what: str, source: str):
    """Rows of a delimited text file as {field: value}, only the columns ``fields`` names. The delimiter is the one of
    ``DELIMITERS`` the header holds most of. A file delimited by ^ never quotes (a quote is an ordinary character)."""
    lines = _lines(binary_file)
    first = next(lines, "")
    delimiter = max(DELIMITERS, key=first.count)
    if not first.count(delimiter):
        raise _layout(source, what, f"delimited header (one of {list(DELIMITERS)})",
                      f"<a first line of {len(first.strip())} characters without a delimiter>")
    quoting = {"quoting": csv.QUOTE_NONE} if delimiter == "^" else {}
    header = next(csv.reader([first], delimiter=delimiter, **quoting))
    index = fields.resolve(header, what, source)
    for values in csv.reader(lines, delimiter=delimiter, **quoting):
        if not any(v.strip() for v in values):
            continue
        yield {f: _unquote(values[i]) if i < len(values) else "" for f, i in index.items()}


def _jsonl_read(binary_file):
    for line in binary_file:
        if line.strip():
            yield json.loads(line)


OLDER = "_older"  # set by ``_best_read`` on every entry but the one kept for its key; the mapper skips it


def _best_read(key_of, rank_of, observe=None):
    """A JSON-lines reader that keeps one entry per key: two passes over the (seekable) file. The first finds, for
    each key, the entry ``rank_of`` ranks highest (a later entry wins a tie, being the newer); the second yields every
    entry, the others marked ``OLDER`` so the mapper skips them with its reason, counted as a skip rather than left
    to the screen as a repeated ID. An entry without a key (``key_of`` gives a false value) is yielded as it is.
    ``observe(row)``, if given, sees each entry in the first pass (for counts). Memory: one small entry per key."""
    def read(binary_file):
        best = {}
        for n, line in enumerate(binary_file):
            if not line.strip():
                continue
            row = json.loads(line)
            if observe is not None:
                observe(row)
            key = key_of(row)
            if key:
                rank = (rank_of(row), n)
                if key not in best or rank >= best[key][0]:
                    best[key] = (rank, n)
        binary_file.seek(0)
        for n, line in enumerate(binary_file):
            if not line.strip():
                continue
            row = json.loads(line)
            key = key_of(row)
            if key and best[key][1] != n:
                row[OLDER] = True
            yield row
    return read


def _maps(mapper, row) -> bool:
    try:
        mapper(row)
        return True
    except Skip:
        return False


def _line(row: dict) -> bytes:
    return (json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def _https(url: str, host: str, what: str) -> str:
    url = (url or "").strip()
    if url.startswith(f"http://{host}/"):
        url = "https://" + url[len("http://"):]
    if not url.startswith(f"https://{host}/"):
        raise ValueError(f"{what} is served from an unexpected place: {url[:120]}")
    return url


# ---- Romania: ONRC open data (data.gov.ro) ----

RO_HOST = "data.gov.ro"
RO_SEARCH = (f"https://{RO_HOST}/api/3/action/package_search?fq=organization:onrc"
             "&sort=metadata_created%20desc&rows=20")
RO_PACKAGE = f"https://{RO_HOST}/api/3/action/package_show?id=" + "{name}"
RO_TITLE = "firme inregistrate"  # "Firme înregistrate la Registrul Comerțului până la data de DD.MM.YYYY"
RO_DATED = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
RO_FILES = ("od_firme", "od_stare_firma", "n_stare_firma")  # the firms, their status codes, the codes' names
RO_FIRMS = Fields(
    {"name": ("DENUMIRE",), "number": ("COD_INMATRICULARE", "NR_INMATRICULARE"),
     "form": ("FORMA_JURIDICA", "FORMA_JURIDICA_DENUMIRE")},
    {"cui": ("CUI", "COD_FISCAL"), "registered": ("DATA_INMATRICULARE",), "euid": ("EUID",),
     "country": ("ADR_TARA", "TARA"), "county": ("ADR_JUDET", "JUDET"), "town": ("ADR_LOCALITATE", "LOCALITATE"),
     "street": ("ADR_DEN_STRADA", "ADR_STRADA", "STRADA"), "streetNumber": ("ADR_NR_STRADA", "ADR_NUMAR", "NR_STRADA"),
     "building": ("ADR_BLOC", "BLOC"), "postcode": ("ADR_COD_POSTAL", "COD_POSTAL"), "sector": ("ADR_SECTOR", "SECTOR")})
RO_STATES = Fields({"number": ("COD_INMATRICULARE", "NR_INMATRICULARE"),
                    "code": ("COD", "COD_STARE", "COD_STARE_FIRMA", "ID_STARE", "STARE")})
RO_STATE_NAMES = Fields({"code": ("COD", "COD_STARE", "ID", "ID_STARE"),
                         "name": ("DENUMIRE", "DENUMIRE_STARE", "DESCRIERE", "STARE")})
# Natural persons' forms: authorised natural person, individual enterprise, family enterprise (and the older family
# association). Their registration numbers start with F; a legal person's with J, a co-operative's with C.
RO_PEOPLE = {"PFA", "II", "IF", "AF", "PF"}
RO_PEOPLE_WORDS = ("PERSOANA FIZICA", "INTREPRINDERE INDIVIDUALA", "INTREPRINDERE FAMILIALA", "ASOCIATIE FAMILIALA")
RO_LEGAL_PREFIXES = ("J", "C")
RO_OLD_NUMBER = re.compile(r"([A-Z])\s*(\d{1,2})\s*/\s*(\d+)\s*/\s*(\d{4})")


def ro_number(value) -> str:
    """A registration number as the register writes it, padding aside: J40/1234/2005 (J 40/01234/2005 too); a number in
    the newer form (J2005001234408) as given, without spaces."""
    text = _clean(value).upper()
    m = RO_OLD_NUMBER.fullmatch(text)
    if m:
        return f"{m[1]}{int(m[2]):02d}/{int(m[3])}/{m[4]}"
    return re.sub(r"\s+", "", text)


def ro_person(form: str, number: str) -> bool:
    """Whether a firm is a natural person's business (PFA, II, IF): by its form, or by its number's F."""
    word = " ".join(re.sub(r"[^A-Z ]", " ", _ascii(form).upper()).split())
    return (word.replace(" ", "") in RO_PEOPLE or word.startswith(RO_PEOPLE_WORDS)
            or number.startswith("F"))


def _ro_title(pkg: dict) -> str:
    return " ".join(_ascii(pkg.get("title") or "").casefold().split())


def _ro_date(pkg: dict) -> str | None:
    m = RO_DATED.search(pkg.get("title") or "")
    if not m:
        return None
    try:
        return date(int(m[3]), int(m[2]), int(m[1])).isoformat()
    except ValueError:
        return None


def _stem(url_or_name: str) -> str:
    base = urllib.parse.urlsplit(url_or_name or "").path.rsplit("/", 1)[-1] or (url_or_name or "")
    return base.rsplit(".", 1)[0].casefold() if "." in base else base.casefold()


def ro_locate(gateway):
    """The newest snapshot's date (from its title) and its three files: (key, 'ro-onrc|<firms>|<states>|<names>')."""
    answer = gateway.get_json(RO_SEARCH)
    try:
        packages = answer["result"]["results"]
    except (KeyError, TypeError):
        raise _layout("ro-onrc", "data.gov.ro's package search", "result.results",
                      sorted(_key_paths(answer, depth=2))) from None
    snapshots = [p for p in packages if isinstance(p, dict) and _ro_title(p).startswith(RO_TITLE)]
    if not snapshots:
        raise ValueError(f"no 'Firme înregistrate' dataset among ONRC's newest {len(packages)} on data.gov.ro "
                         f"(titles: {[(p.get('title') or '')[:80] for p in packages if isinstance(p, dict)][:20]})")
    newest = max(snapshots, key=lambda p: (_ro_date(p) or "", p.get("metadata_created") or ""))
    resources = newest.get("resources")
    if not resources:
        resources = gateway.get_json(RO_PACKAGE.format(name=urllib.parse.quote(newest.get("name") or "")))[
            "result"]["resources"]
    urls = []
    for stem in RO_FILES:
        found = next((r for r in resources if _stem(r.get("url")) == stem or _stem(r.get("name")) == stem), None)
        if not found:
            raise _layout("ro-onrc", f"the dataset {(newest.get('name') or '')[:80]}", f"file {stem}",
                          sorted({_stem(r.get("url")) or _stem(r.get("name")) for r in resources})[:40])
        urls.append(_https(found.get("url"), RO_HOST, f"ONRC's {stem}"))
    key = _ro_date(newest) or (newest.get("metadata_created") or "")[:10]
    if not key:
        raise ValueError(f"the ONRC dataset {(newest.get('name') or '')[:80]} has no date in its title")
    return key, "|".join(["ro-onrc", *urls])


def ro_fetch(gateway, url: str, out) -> int:
    """Download the three files one after another, join each firm to its status names, drop natural persons, and write
    one JSON line per legal person with only the fields ``RO_FIRMS`` names (and its status). Counts go in a ``ro-read``
    event: rows, natural persons dropped, statuses found, and the legal forms (a register's words, never a person's)."""
    _, firms_url, states_url, names_url = url.split("|")
    counts, forms, dropped_forms = Counter(), Counter(), Counter()
    with tempfile.TemporaryDirectory(prefix="ro-onrc-") as work:
        def download(target, name):
            path = f"{work}/{name}"
            with open(path, "wb") as f:
                gateway.download(target, f)
            return path

        path = download(names_url, "names.csv")
        with open(path, "rb") as f:
            names = {_clean(r["code"]): _clean(r["name"]) for r in _csv_rows(f, RO_STATE_NAMES, "N_STARE_FIRMA",
                                                                             "ro-onrc")}
        os.remove(path)  # the disk is memory on Cloud Run
        states = {}
        path = download(states_url, "states.csv")
        with open(path, "rb") as f:
            for r in _csv_rows(f, RO_STATES, "OD_STARE_FIRMA", "ro-onrc"):
                number, code = ro_number(r["number"]), sys.intern(_clean(r["code"]))
                if not number or not code:
                    continue
                counts["status rows"] += 1
                seen = states.get(number)
                if seen is None:
                    states[number] = code
                elif code not in seen.split("|"):
                    states[number] = sys.intern(f"{seen}|{code}")
        os.remove(path)
        path = download(firms_url, "firms.csv")
        out.write(b"\n")  # never an empty file (the run's file check refuses one)
        written = 1
        with open(path, "rb") as f:
            for r in _csv_rows(f, RO_FIRMS, "OD_FIRME", "ro-onrc"):
                counts["firms"] += 1
                number, form = ro_number(r.get("number")), _clean(r.get("form"))
                if ro_person(form, number):
                    counts["natural persons dropped"] += 1
                    dropped_forms[form or "(none)"] += 1
                    continue
                codes = states.get(number)
                counts["with a status" if codes else "without a status"] += 1
                unnamed = [c for c in (codes or "").split("|") if c and c not in names]
                counts["status codes without a name"] += len(unnamed)
                status = "; ".join(sorted({names.get(c, c) for c in (codes or "").split("|") if c}))
                forms[form or "(none)"] += 1
                written += out.write(_line({**{k: _clean(v) for k, v in r.items() if _clean(v)}, "number": number,
                                            **({"status": status} if status else {})}))
                counts["written"] += 1
        os.remove(path)
    _event({"event": "ro-read", "source": "ro-onrc", **{k.replace(" ", "_"): v for k, v in counts.items()},
            "status_names": len(names), "forms": dict(forms.most_common(40)),
            "dropped_forms": dict(dropped_forms.most_common(20))})
    return written


def ro_record(row: dict) -> dict:
    number, name = _clean(row.get("number")), _clean(row.get("name"))
    if not number or not name:
        raise Skip("no registration number or name")
    if ro_person(_clean(row.get("form")), number):  # never written by ro_fetch; checked again all the same
        raise Skip("a natural person's business (PFA, II, IF)")
    if not number.startswith(RO_LEGAL_PREFIXES):
        raise Skip("a registration number that isn't a legal person's (J) or a co-operative's (C)")
    country = _clean(row.get("country")).upper()
    street = " ".join(p for p in (_clean(row.get("street")), _clean(row.get("streetNumber"))) if p)
    building = _clean(row.get("building"))
    line = ", ".join(p for p in (street, f"Bl. {building}" if building else "") if p)
    sector = _clean(row.get("sector"))
    town = _clean(row.get("town"))
    if sector and sector.isdigit() and town and "SECTOR" not in town.upper():
        town = f"{town}, Sector {int(sector)}"
    postcode = _clean(row.get("postcode"))
    return {
        "directoryId": mint("RO", "RO-ONRC", number),
        "legalName": name,
        "legalForm": _clean(row.get("form")) or None,
        "legalJurisdiction": "RO",
        "registrationAuthority": "RO-ONRC",
        "registrationNumber": number,
        "legalStatus": _clean(row.get("status")) or None,
        "incorporationDate": _dmy(row.get("registered")),
        "legalAddress": _address(addressLines=[line] if line else [], city=town,
                                 region=_clean(row.get("county")),
                                 postalCode=postcode if postcode.isdigit() else "",
                                 country="RO" if country in ("", "RO", "ROMANIA", "ROMÂNIA") else "")
        if line or town else None,
        "recordMode": "mirror",
    }


ROMANIA = Profile(
    source="ro-onrc", job="ingest-ro", store="ro-onrc", filename="ro-onrc", extension=".jsonl", file_url="",
    guard_names=True, ra="RO-ONRC", read=_jsonl_read, mapper=ro_record, locate=ro_locate, fetch=ro_fetch)


# ---- JSON streamed: arrays, wrapped arrays and JSON lines ----

DECODER = json.JSONDecoder()
WHOLE_OBJECT = 64 << 20  # a top-level object larger than this is a wrapper around the entities, read as a stream


class _TooBig(Exception):
    pass


class _Stream:
    """A JSON text read in chunks: ``value()`` decodes the next value, reading on as far as it needs."""

    def __init__(self, text, what: str, chunk: int):
        self.text, self.what, self.chunk = text, what, chunk
        self.buf, self.pos, self.eof = "", 0, False

    def fill(self) -> bool:
        if self.eof:
            return False
        data = self.text.read(self.chunk)
        if not data:
            self.eof = True
            return False
        self.buf, self.pos = self.buf[self.pos:] + data, 0
        return True

    def peek(self) -> str:
        """The next character that isn't white space ('' at the end)."""
        while True:
            while self.pos < len(self.buf) and self.buf[self.pos] in " \t\r\n":
                self.pos += 1
            if self.pos < len(self.buf):
                return self.buf[self.pos]
            if not self.fill():
                return ""

    def value(self, limit: int = None):
        while True:
            try:
                found, end = DECODER.raw_decode(self.buf, self.pos)
                if end == len(self.buf) and not isinstance(found, (dict, list, str)) and self.fill():
                    continue  # a number or word at the chunk's end may go on in the next chunk
                self.pos = end
                return found
            except ValueError:
                if limit is not None and len(self.buf) - self.pos > limit:
                    raise _TooBig() from None
                if not self.fill():
                    raise ValueError(f"{self.what} ends part-way through a JSON value") from None

    def expect(self, char: str):
        if self.peek() != char:
            raise ValueError(f"{self.what}: expected {char!r} in the JSON")
        self.pos += 1


def json_entities(text, is_entity, what: str, chunk: int = 1 << 20):
    """The objects of a JSON text, streamed (never the whole document in memory): the elements of a top-level array,
    of the first array in a top-level wrapper object ({"results": [...]}), or one object after another (JSON lines).
    Several documents one after another (parts joined) are read in turn. ``is_entity(dict)`` tells an entity from a
    wrapper."""
    s = _Stream(text, what, chunk)

    def array():
        s.expect("[")
        while True:
            c = s.peek()
            if c == "]":
                s.pos += 1
                return
            if c == ",":
                s.pos += 1
                continue
            if c == "":
                raise ValueError(f"{what}: a JSON array isn't closed")
            yield s.value()

    def wrapper():  # a large top-level object: the first array in it holds the entities
        s.expect("{")
        streamed = False
        while True:
            c = s.peek()
            if c == "}":
                s.pos += 1
                break
            if c == ",":
                s.pos += 1
                continue
            if c != '"':
                raise ValueError(f"{what}: a JSON object's key was expected")
            s.value()
            s.expect(":")
            if s.peek() == "[" and not streamed:
                streamed = True
                yield from array()
            else:
                s.value()
        if not streamed:
            raise ValueError(f"{what}: a large JSON object without an array in it")

    while True:
        c = s.peek()
        if c == "":
            return
        if c == "[":
            yield from array()
        elif c == "{":
            try:
                found = s.value(limit=WHOLE_OBJECT)
            except _TooBig:  # nothing consumed: the stream still starts at the object's {
                yield from wrapper()
                continue
            if is_entity(found):
                yield found
            else:
                lists = [v for v in found.values() if isinstance(v, list) and v and isinstance(v[0], dict)]
                if lists:
                    yield from lists[0]
                else:
                    yield found  # the caller's layout check names its keys
        else:
            raise ValueError(f"{what} isn't JSON (a value starting with neither [ nor {{)")


# ---- Slovakia: the register of legal persons (RPO), the monthly snapshot ----

SK_HOST = "frkqbrydxwdp.compat.objectstorage.eu-frankfurt-1.oraclecloud.com"
SK_DEFAULTS = {"bucket": "susr-rpo", "max_listing_pages": 20}  # the bucket's name is not confirmed
SK_PART = re.compile(r"(?:^|/)init_(\d{4}-\d{2}-\d{2})_(\d+)\.json\.gz$")
SK_S3 = "{http://s3.amazonaws.com/doc/2006-03-01/}"
# Kept as each entity is read (compared without case); statutory bodies, stakeholders and every other field are never
# written.
SK_KEEP = {"id", "identifiers", "fullnames", "alternativenames", "addresses", "legalforms", "establishment",
           "termination", "sourceregister"}
SK_IDS = ("identifiers", "ico", "ičo")
SK_NAMES = ("fullnames", "names", "fullname", "name")
SK_PEOPLE_CODES = {str(c) for c in range(101, 109)}  # Slovak legal-form codes 101-108: natural persons in business
SK_PEOPLE_WORDS = ("fyzick", "rolnik", "slobodne povolanie", "zivnostnik", "samostatne hospodariac")
SK_LEGAL_WORDS = (
    "spolocnost", "druzstvo", "nadacia", "fond", "organizacia", "zdruzenie", "spolok", "podnik", "banka", "komora",
    "obec", "mesto", "kraj", "strana", "hnutie", "cirkev", "nabozensk", "institucia", "zvaz", "jednota", "unia",
    "spolocenstvo", "pravnick", "zastupenie", "urad", "ministerstvo", "poistovna", "agentura", "skola", "univerzit")
SK_ACTIVE, SK_ENDED = "Registrovaný", "Zaniknutý"  # built from the termination date
# An address's country, as the RPO codes it (ISO 3166-1 numeric) or names it in Slovak. A foreign entity's address is
# often its only place (the first trial, 2026-12-27: 8 records with neither a jurisdiction nor a country), so a
# foreign country is kept, never dropped. Anything else is read by its English name or two-letter code, if it is one.
SK_COUNTRY_CODES = {
    "703": "SK", "203": "CZ", "348": "HU", "040": "AT", "276": "DE", "616": "PL", "804": "UA", "840": "US",
    "826": "GB", "528": "NL", "756": "CH", "250": "FR", "380": "IT", "196": "CY", "056": "BE", "442": "LU",
    "724": "ES", "643": "RU", "705": "SI", "191": "HR", "688": "RS", "642": "RO", "100": "BG", "208": "DK",
    "752": "SE", "578": "NO", "246": "FI", "372": "IE", "620": "PT", "300": "GR", "440": "LT", "428": "LV",
    "233": "EE", "156": "CN", "392": "JP", "410": "KR", "124": "CA", "036": "AU", "376": "IL", "792": "TR",
    "438": "LI", "492": "MC", "470": "MT", "112": "BY", "498": "MD", "070": "BA", "807": "MK", "008": "AL",
}
SK_COUNTRY_NAMES = {
    "slovenska republika": "SK", "slovensko": "SK", "ceska republika": "CZ", "cesko": "CZ", "madarsko": "HU",
    "rakusko": "AT", "rakuska republika": "AT", "nemecko": "DE", "spolkova republika nemecko": "DE", "polsko": "PL",
    "polska republika": "PL", "ukrajina": "UA", "spojene staty americke": "US", "spojene kralovstvo": "GB",
    "spojene kralovstvo velkej britanie a severneho irska": "GB", "holandsko": "NL", "holandske kralovstvo": "NL",
    "svajciarsko": "CH", "svajciarska konfederacia": "CH", "francuzsko": "FR", "francuzska republika": "FR",
    "taliansko": "IT", "talianska republika": "IT", "cyprus": "CY", "cyperska republika": "CY", "belgicko": "BE",
    "belgicke kralovstvo": "BE", "luxembursko": "LU", "spanielsko": "ES", "spanielske kralovstvo": "ES",
    "ruska federacia": "RU", "rusko": "RU", "slovinsko": "SI", "chorvatsko": "HR", "srbsko": "RS", "rumunsko": "RO",
    "bulharsko": "BG", "dansko": "DK", "svedsko": "SE", "norsko": "NO", "finsko": "FI", "irsko": "IE",
    "portugalsko": "PT", "grecko": "GR", "litva": "LT", "lotyssko": "LV", "estonsko": "EE", "cina": "CN",
    "japonsko": "JP", "kanada": "CA", "australia": "AU", "izrael": "IL", "turecko": "TR", "lichtenstajnsko": "LI",
    "monako": "MC", "malta": "MT", "bielorusko": "BY", "moldavsko": "MD",
}


def sk_country(code, word) -> str | None:
    """An address's country as an ISO code, from the RPO's code or its Slovak (or English) name; None if unknown."""
    code = _clean(code).upper()
    if code in SK_COUNTRY_CODES.values():
        return code
    if code.isdigit() and code.zfill(3) in SK_COUNTRY_CODES:
        return SK_COUNTRY_CODES[code.zfill(3)]
    folded = " ".join(_ascii(word).casefold().split())
    return SK_COUNTRY_NAMES.get(folded) or country_code(word)


def _sk_base() -> str:
    cfg = {**SK_DEFAULTS, **_settings("sk-rpo")}
    return f"https://{SK_HOST}/{urllib.parse.quote(str(cfg['bucket']))}"


def sk_listing(gateway, prefix: str = "batch-init/") -> list:
    """Every object name under ``prefix`` in the RPO's bucket (an S3 ListObjectsV2 listing, page after page)."""
    cfg = {**SK_DEFAULTS, **_settings("sk-rpo")}
    base, names, token = _sk_base(), [], None
    for _ in range(int(cfg["max_listing_pages"])):
        query = {"list-type": "2", "prefix": prefix, **({"continuation-token": token} if token else {})}
        target = f"{base}?{urllib.parse.urlencode(query)}"
        page = io.BytesIO()
        try:
            gateway.download(target, page)
        except FetchError as exc:
            raise FetchError(f"the RPO's bucket listing failed ({exc}); the bucket's name is an assumption "
                             f"(pipeline.api.bucket, now {cfg['bucket']!r})", exc.status) from exc
        try:
            root = ET.fromstring(page.getvalue())
        except ET.ParseError:
            raise ValueError(f"the RPO's bucket listing isn't an S3 XML listing "
                             f"({len(page.getvalue())} bytes)") from None
        ns = SK_S3 if root.tag.startswith(SK_S3) else ""
        names += [k.text or "" for k in root.iter(f"{ns}Key")]
        if (root.findtext(f"{ns}IsTruncated") or "").lower() != "true":
            return names
        token = root.findtext(f"{ns}NextContinuationToken")
        if not token:
            return names
    raise FetchError(f"the RPO's bucket listing ran past {cfg['max_listing_pages']} pages")


def sk_locate(gateway):
    """The newest monthly snapshot's parts: (key, 'sk-rpo|<part 1>|<part 2>|...')."""
    names = sk_listing(gateway)
    sets = {}
    for name in names:
        m = SK_PART.search(name)
        if m:
            sets.setdefault(m[1], []).append((int(m[2]), name))
    if not sets:
        raise _layout("sk-rpo", "the RPO's batch-init listing", "init_<date>_<nnn>.json.gz files",
                      sorted(names)[:40])
    day = max(sets)
    parts = [name for _, name in sorted(sets[day])]
    base = _sk_base()
    return (f"init {day} ({len(parts)} parts)",
            "|".join(["sk-rpo", *(f"{base}/{urllib.parse.quote(p)}" for p in parts)]))


def _keyed(entity: dict, names) -> object:
    lowered = {str(k).casefold(): v for k, v in entity.items()}
    return next((lowered[n] for n in names if n in lowered), None)


def _sk_is_entity(found: dict) -> bool:
    return _keyed(found, SK_IDS) is not None or _keyed(found, SK_NAMES) is not None


def _valid_now(items):
    """Of a field's dated entries ({value, validFrom, validTo}), the current one: open-ended first, then the latest."""
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return items
    entries = [i for i in items if isinstance(i, dict)]
    if not entries:
        return items[-1] if items else None
    pool = [i for i in entries if not _clean(i.get("validTo"))] or entries
    return max(pool, key=lambda i: (_clean(i.get("validFrom")), _clean(i.get("validTo"))))


def _text(value) -> str:
    """A field's text: a string, or the ``value`` of a {value, code} entry (nested or not)."""
    for _ in range(4):
        if isinstance(value, dict):
            value = value.get("value")
        else:
            break
    return _clean(value) if isinstance(value, (str, int)) else ""


def _code_word(value) -> tuple:
    """(code, word) of a coded entry: {"value": {"code": "112", "value": "..."}} or {"code": ..., "value": ...}."""
    code = ""
    for _ in range(4):
        if isinstance(value, dict):
            code = _clean(value.get("code")) or code
            value = value.get("value")
        else:
            break
    return code, (_clean(value) if isinstance(value, (str, int)) else "")


def sk_form(entity: dict) -> tuple:
    """The current legal form's (code, word)."""
    return _code_word(_valid_now(_keyed(entity, ("legalforms", "legalform"))))


def sk_person(code: str, word: str) -> bool:
    folded = _ascii(word).casefold()
    return code in SK_PEOPLE_CODES or any(w in folded for w in SK_PEOPLE_WORDS)


def sk_fetch(gateway, url: str, out) -> int:
    """Each part in turn: downloaded, streamed, every entity cut down to ``SK_KEEP`` and natural persons (and entities
    without a legal form) dropped, one JSON line per entity kept. The first entity of each part must have an identifier
    and a name: if not, the run stops with its key paths."""
    parts = url.split("|")[1:]
    counts, forms, not_kept = Counter(), Counter(), set()
    out.write(b"\n")
    written = 1
    for n, part in enumerate(parts, 1):
        with tempfile.TemporaryFile(prefix="sk-rpo-") as f:
            gateway.download(part, f)
            f.seek(0)
            text = io.TextIOWrapper(gzip.GzipFile(fileobj=f), encoding="utf-8")
            what = f"RPO part {n} of {len(parts)}"
            for i, entity in enumerate(json_entities(text, _sk_is_entity, what)):
                if not isinstance(entity, dict):
                    raise _layout("sk-rpo", what, "JSON objects", f"<a {type(entity).__name__} where an entity was "
                                                                  "expected>")
                if i == 0 and (_keyed(entity, SK_IDS) is None or _keyed(entity, SK_NAMES) is None):
                    raise _layout("sk-rpo", f"{what}'s first entity", f"identifier ({SK_IDS}) or name ({SK_NAMES})",
                                  sorted(_key_paths(entity))[:80])
                counts["entities"] += 1
                not_kept.update(k for k in entity if str(k).casefold() not in SK_KEEP and JSON_KEY.fullmatch(str(k)))
                code, word = sk_form(entity)
                if not code and not word:
                    counts["no legal form, dropped"] += 1
                    continue
                if sk_person(code, word):
                    counts["natural persons dropped"] += 1
                    continue
                forms[f"{code} {word}".strip()] += 1
                written += out.write(_line({k: v for k, v in entity.items() if str(k).casefold() in SK_KEEP}))
                counts["written"] += 1
        counts["parts"] += 1
    _event({"event": "sk-read", "source": "sk-rpo", **{k.replace(" ", "_").replace(",", ""): v
                                                       for k, v in counts.items()},
            "forms": dict(forms.most_common(60)), "reason": "fields not kept: " + ", ".join(sorted(not_kept))[:1500]})
    return written


def _sk_ico(entity: dict) -> str:
    found = _keyed(entity, SK_IDS)
    current = _valid_now(found) if isinstance(found, (list, dict)) else found
    digits = re.sub(r"\D", "", _text(current) if isinstance(current, dict) else _clean(current))
    return digits.zfill(8) if 6 <= len(digits) <= 8 else ""


def _sk_address(entity: dict) -> dict | None:
    a = _valid_now(_keyed(entity, ("addresses", "address")))
    if not isinstance(a, dict):
        return None
    street = _clean(a.get("street"))
    numbers = "/".join(x for x in (_clean(a.get("regNumber")) if _clean(a.get("regNumber")) not in ("", "0") else "",
                                   _clean(a.get("buildingNumber"))) if x)
    line = " ".join(x for x in (street, numbers) if x)
    codes = a.get("postalCodes") or a.get("postalCode") or []
    postcode = re.sub(r"\s", "", _clean(codes[0] if isinstance(codes, list) and codes else codes))
    town = _text(a.get("municipality"))
    code, country = _code_word(a.get("country"))
    # No country written on a real address means Slovakia; an entry with nothing in it says no place at all.
    slovak = code == "SVK" or (not code and not country and (line or town))
    iso = "SK" if slovak else sk_country(code, country)
    if not (line or town or iso):
        return None
    return _address(addressLines=[line] if line else [], city=town, postalCode=postcode if postcode.isdigit() else "",
                    country=iso or "")


def _sk_date(value) -> str | None:
    """'2001-07-19', '2001-07-19T00:00:00' or '19.07.2001' as an ISO date; anything else None."""
    text = _clean(_text(value) if isinstance(value, dict) else value)
    if re.match(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            return None
    return _dmy(text)


def sk_rank(entity: dict) -> tuple:
    """Which of an IČO's entries to keep (the snapshot holds more than one for some IČOs, 2026-12-27: about 1,400):
    one the mapper takes, then a current one (no termination), then the latest established."""
    return (_maps(sk_record, entity), not _sk_date(entity.get("termination")), _sk_date(entity.get("establishment")) or "")


def sk_record(entity: dict) -> dict:
    if entity.get(OLDER):
        raise Skip("another entry of the same IČO is kept (a current one, else the latest)")
    code, word = sk_form(entity)
    if not code and not word:
        raise Skip("no legal form")
    if sk_person(code, word):  # never written by sk_fetch; checked again all the same
        raise Skip("a natural person in business (sole trader, farmer, liberal profession)")
    folded = _ascii(word).casefold()
    if not any(w in folded for w in SK_LEGAL_WORDS):
        raise Skip(f"legal form not reviewed: {code or word[:60]}")
    ico = _sk_ico(entity)
    name = _text(_valid_now(_keyed(entity, SK_NAMES)))
    if not ico:
        raise Skip("no IČO")
    if not name:
        raise Skip("no name")
    foreign = "zahranicn" in folded  # a foreign entity's branch or representation: registered here, formed elsewhere
    ended = _sk_date(entity.get("termination"))
    return {
        "directoryId": mint("SK", "SK-RPO", ico),
        "legalName": name,
        "legalForm": word or None,
        "legalJurisdiction": None if foreign else "SK",
        "registrationAuthority": "SK-RPO",
        "registrationNumber": ico,
        "legalStatus": SK_ENDED if ended else SK_ACTIVE,
        "incorporationDate": None if foreign else _sk_date(entity.get("establishment")),
        "dissolutionDate": ended,
        "legalAddress": _sk_address(entity),
        "recordMode": "mirror",
    }


SLOVAKIA = Profile(
    source="sk-rpo", job="ingest-sk", store="sk-rpo", filename="sk-rpo", extension=".jsonl", file_url="",
    guard_names=True, ra="SK-RPO", read=_best_read(_sk_ico, sk_rank), mapper=sk_record, locate=sk_locate,
    fetch=sk_fetch)


# ---- United States, Virginia: SCC business entities on the Virginia Open Data Portal ----

# The owner chose this route on 2026-12-28: the CIS download page served our job only its menu (its file link sits
# behind a browser-only step, never worked around), and the same register is published on data.virginia.gov by the
# SCC, one dataset per kind of entity, each one file (CSV or XLSX), last refreshed in March 2026. Records carry
# their file's date as an ``as-of:`` label, as for other dated snapshots.
VA_HOST = "data.virginia.gov"
VA_PAGE = f"https://{VA_HOST}/organization/state-corporate-commission"
VA_PACKAGE = f"https://{VA_HOST}/api/3/action/package_show?id=" + "{name}"
# The datasets read, by their names on the portal. Officers, mergers, amendments, liens, reserved names, the PSA list
# and general partnerships (usually people) are never fetched.
VA_PACKAGES = {"corporation": "Corporation", "llc-limited-liability-company": "Limited liability company",
               "limited-partnership": "Limited partnership", "business-trusts": "Business trust"}
VA_FORMATS = ("csv", "xlsx")
VA_FIELDS = Fields(
    {"id": ("ID", "EntityID", "Entity ID", "Entity Number", "EntityNo", "Number"),
     "name": ("Name", "EntityName", "Entity Name")},
    {"status": ("Status", "EntityStatus", "Entity Status", "StatusDescription"),
     "formed": ("IncDate", "IncorpDate", "Incorporation Date", "FormationDate", "Formation Date", "OrganizationDate",
                "OrgDate", "DateFormed", "CreationDate", "RegistrationDate"),
     "place": ("StateInc", "IncState", "IncorpState", "State of Incorporation", "StateOfFormation",
               "State of Formation", "FormationState", "Jurisdiction", "Jurisdiction of Formation", "Domicile", "DomicileState", "HomeState"),
     "street1": ("Street1", "Street 1", "Address1", "AddressLine1", "PrincipalStreet1", "POStreet1"),
     "street2": ("Street2", "Street 2", "Address2", "AddressLine2", "PrincipalStreet2", "POStreet2"),
     "city": ("City", "PrincipalCity", "POCity"), "state": ("State", "PrincipalState", "POState"),
     "zip": ("Zip", "ZipCode", "PostalCode", "PrincipalZip", "POZip")},
    prefixes=("corporation", "corp", "llc", "lp", "bt", "entity", "business"))
VA_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _va_resource(package: dict, name: str) -> dict:
    """The dataset's data file: its one CSV or XLSX resource (the CSV if it has both)."""
    resources = [r for r in package.get("resources") or [] if isinstance(r, dict)]
    for wanted in VA_FORMATS:
        found = next((r for r in resources if _clean(r.get("format")).casefold() == wanted
                      or (r.get("url") or "").casefold().split("?")[0].endswith("." + wanted)),
                     None)
        if found:
            return found
    raise _layout("us-va-scc", f"the portal's dataset {name}", f"CSV or XLSX file (one of {list(VA_FORMATS)})",
                  [f"{_clean(r.get('format'))[:10]} {_stem(r.get('url'))[:60]}" for r in resources][:20])


def va_locate(gateway):
    """Each dataset's file and the day it was changed: (the newest day, 'us-va-scc|<dataset>@<day>=<url>|...'). All four
    must be there: a dataset left out for a day would look like thousands of entities removed."""
    files, days = [], []
    for name in VA_PACKAGES:
        answer = gateway.get_json(VA_PACKAGE.format(name=name))
        package = answer.get("result") if isinstance(answer, dict) else None
        if not isinstance(package, dict):
            raise _layout("us-va-scc", f"the portal's answer for the dataset {name}", "result",
                          sorted(_key_paths(answer, depth=2)))
        resource = _va_resource(package, name)
        url = _https(resource.get("url"), VA_HOST, f"Virginia's {name} file")
        stamps = (resource.get("last_modified"), resource.get("created"), package.get("metadata_modified"))
        day = next((m[0] for m in (VA_DAY.match(_clean(s)) for s in stamps) if m), None)
        if not day:
            raise ValueError(f"Virginia's {name} file doesn't say when it was changed")
        days.append(day)
        files.append(f"{name}@{day}={url}")
    return max(days), "|".join(["us-va-scc", *files])


def _va_rows(path: str, what: str, sheets: Counter | None = None):
    """Rows of one downloaded file (CSV, or an XLSX's sheets) as {field: value}, only VA_FIELDS' columns.

    A worksheet holds at most XLSX_MAX_ROWS rows, so a larger table goes on in the next sheet (the first trial read
    1,048,570 LLCs from the first sheet alone, 2026-12-29). A later sheet is read when it starts with the first sheet's
    header (which is skipped), or, with no header, when the sheet before it was full. Any other sheet (notes, a
    legend) is left out. ``sheets`` counts the sheets read, the sheets left out and the full sheets. A CSV is
    counted as cut ("last sheet full") when it holds a header and XLSX_MAX_ROWS - 1 rows or more: it was probably
    saved from a full sheet."""
    sheets = sheets if sheets is not None else Counter()
    with open(path, "rb") as f:
        head = f.read(4)
        f.seek(0)
        if head != b"PK\x03\x04":
            # A CSV saved from a workbook is cut where the sheet was: a header and XLSX_MAX_ROWS - 1 rows (the 2026-12-31
            # trial's LLC file was a CSV of exactly that many rows, which the sheet counts never saw).
            count = 0
            for row in _csv_rows(f, VA_FIELDS, what, "us-va-scc"):
                count += 1
                yield row
            sheets["csv"] = 1
            sheets["last sheet full"] = int(count + 1 >= XLSX_MAX_ROWS)  # probably cut at a sheet's row limit
            return
        data = f.read()
    rows = xlsx_rows(data)
    header = next(rows, None)
    if not header:
        raise _layout("us-va-scc", what, "header row", "<an empty sheet>")
    index = VA_FIELDS.resolve(header, what, "us-va-scc")
    wanted = [_clean(v) for v in header]
    used = [1]  # rows of the sheet being read, its header included

    def values_of(rows):
        for values in rows:
            used[0] += 1
            if any(_clean(v) for v in values):
                yield {f: _clean(values[i]) if i < len(values) else "" for f, i in index.items()}

    yield from values_of(rows)
    sheets["read"] += 1
    for n in range(1, xlsx_sheet_count(data)):
        full = used[0] >= XLSX_MAX_ROWS
        sheets["full"] += full
        rows = xlsx_rows(data, n)
        first = next(rows, None)
        if first is not None and [_clean(v) for v in first] == wanted:
            used[0] = 1  # its header: skipped
        elif first is not None and full:
            used[0] = 0
            yield from values_of([first])  # no header: the full sheet's table goes on
        else:
            sheets["left out"] += 1
            used[0] = 0
            continue
        yield from values_of(rows)
        sheets["read"] += 1
    sheets["full"] += used[0] >= XLSX_MAX_ROWS
    sheets["last sheet full"] = int(used[0] >= XLSX_MAX_ROWS)  # nothing after it: probably cut at the row limit
    del data


def va_fetch(gateway, url: str, out) -> int:
    """Download each dataset's file in turn (one at a time: the disk is memory), and write one JSON line per entity
    with only VA_FIELDS' columns, its kind and its file's day. Counts go in a ``va-read`` event."""
    _, *files = url.split("|")
    counts, days, sheets = Counter(), {}, {}
    out.write(b"\n")  # never an empty file (the run's file check refuses one)
    written = 1
    with tempfile.TemporaryDirectory(prefix="us-va-scc-") as work:
        for entry in files:
            label, _, target = entry.partition("=")
            name, _, day = label.partition("@")
            kind = VA_PACKAGES[name]
            days[kind] = day
            path = f"{work}/{name}"
            with open(path, "wb") as f:
                gateway.download(target, f)
            sheets[kind] = Counter()
            for row in _va_rows(path, f"the {name} file", sheets[kind]):
                written += out.write(_line({**{k: v for k, v in row.items() if v}, "_kind": kind, "_asof": day}))
                counts[kind] += 1
            os.remove(path)
    # A workbook whose last sheet read is full was probably cut at the row limit: its entities past it are missing.
    _event({"event": "va-read", "source": "us-va-scc", "as_of": days, "rows": dict(counts),
            "sheets": {k: dict(v) for k, v in sheets.items() if v},
            "atRowLimit": sorted(k for k, v in sheets.items() if v.get("last sheet full"))})
    return written


def _va_date(value) -> str | None:
    text = _clean(value).split(" ")[0].split("T")[0]
    if re.fullmatch(r"\d{5}(\.\d+)?", text):  # a workbook's date: days since 1899-12-30
        return (date(1899, 12, 30) + timedelta(days=int(text[:5]))).isoformat()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if m:
        text = f"{m[3]}-{int(m[1]):02d}-{int(m[2]):02d}"
    elif re.fullmatch(r"\d{8}", text):
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        found = date.fromisoformat(text[:10])
    except ValueError:
        return None
    return found.isoformat() if found.year > 1700 else None


def va_jurisdiction(place: str) -> str | None:
    place = _clean(place).upper()
    if place in ("VA", "VIRGINIA"):
        return "US-VA"
    return us_jurisdiction(place) if place else None


def va_state(value) -> str:
    """The address's state as its two-letter code: the SCC's files write most states in words ("VIRGINIA", "NEW
    YORK"; the 2026-12-31 trial had 0% of addresses with a country, since only a code makes an address American).
    Anything else (a code, a foreign region, empty) is kept as written."""
    value = _clean(value)
    return US_NAMES.get(value.upper(), value)


def _va_number(row: dict) -> str:
    return _clean(row.get("id")).upper()


def _va_key(row: dict) -> tuple | None:
    """An entity's key within its dataset: the same number on several rows of one file is one entity."""
    number = _va_number(row)
    return (row.get("_kind") or "", number) if number else None


def va_rank(row: dict) -> tuple:
    """Which of a number's rows in one dataset to keep (the first trial, 2026-12-29: 22,418 repeated numbers): one the
    mapper takes, then the fullest; a tie goes to the later row."""
    return (_maps(va_record, row), sum(1 for k, v in row.items() if not k.startswith("_") and _clean(v)))


def _va_shape(value) -> str:
    """A value's shape (digits as 9, letters as A, cut to 12), never the value: for the read's counts."""
    return re.sub(r"[^\W\d_]", "A", re.sub(r"\d", "9", _clean(value)))[:12] or "(empty)"


class _VaRepeats:
    """Counts, in the reader's first pass, the numbers found in more than one dataset (a different entity, or one
    entity in two files?), the shapes of the address's state column, each dataset's number shapes (the first
    trial's main shape was 55%) and the places of formation va_jurisdiction can't read (the 2026-12-30 trial left
    113 foreign entities with neither a jurisdiction nor a country); written as a ``va-repeats`` event. A place of
    formation is a state or country, never an address, so its value is counted (cut to 30 characters)."""

    def __init__(self):
        self.kind_of, self.across, self.states, self.shapes, self.rows = {}, Counter(), Counter(), Counter(), 0
        self.places = Counter()

    def __call__(self, row: dict):
        self.rows += 1
        number, kind = _va_number(row), row.get("_kind") or ""
        if number:
            first = self.kind_of.setdefault(number, kind)
            if first != kind:
                self.across[f"{first} / {kind}"] += 1
        if kind:
            self.states[_va_shape(row.get("state"))] += 1
            self.shapes[f"{kind}: {_va_shape(number)}"] += 1
        if va_jurisdiction(row.get("place")) is None:
            self.places[f"{kind}: {_clean(row.get('place')).upper()[:30] or '(empty)'}"] += 1

    def report(self):
        _event({"event": "va-repeats", "source": "us-va-scc", "rows": self.rows,
                "numbersInAnotherDataset": dict(self.across.most_common(12)),
                "stateShapes": dict(self.states.most_common(8)), "numberShapes": dict(self.shapes.most_common(12)),
                "unreadPlaces": dict(self.places.most_common(15)), "unreadPlacesTotal": sum(self.places.values())})
        self.__init__()  # a fresh count for the next read (a download tried again)


def _va_read():
    repeats = _VaRepeats()
    inner = _best_read(_va_key, va_rank, observe=repeats)

    def read(binary_file):
        rows = inner(binary_file)
        first = next(rows, None)  # the first pass is done once the first row comes back
        repeats.report()
        if first is not None:
            yield first
            yield from rows
    return read


def va_record(row: dict) -> dict:
    if row.get(OLDER):
        raise Skip("another row of the same entity in its dataset is kept (the fullest, else the latest)")
    number, name = _va_number(row), _clean(row.get("name"))
    if not number or not name:
        raise Skip("no entity ID or name")
    jurisdiction = va_jurisdiction(row.get("place"))
    address = us_address(row.get("city"), va_state(row.get("state")), row.get("zip"),
                         lines=(row.get("street1"), row.get("street2")))
    asof = _clean(row.get("_asof"))
    return {
        "directoryId": mint("US", "US-VA-SCC", number),
        "legalName": name,
        "legalForm": row.get("_kind") or None,
        "legalJurisdiction": jurisdiction,
        "registrationAuthority": "US-VA-SCC",
        "registrationNumber": number,
        "legalStatus": _clean(row.get("status")) or None,
        # A foreign entity's date is when it registered in Virginia, not when it was formed.
        "incorporationDate": _va_date(row.get("formed")) if jurisdiction == "US-VA" else None,
        "legalAddress": address if address.get("city") or address.get("addressLines") else None,
        # The portal's files are refreshed now and then (last in March 2026): every record says how old it is.
        "labels": [f"as-of:{asof}"] if asof else [],
        "recordMode": "mirror",
    }


VIRGINIA = Profile(
    source="us-va-scc", job="ingest-va", store="us-va-scc", filename="us-va-scc", extension=".jsonl", file_url=VA_PAGE,
    guard_names=True, ra="US-VA-SCC", read=_va_read(), mapper=va_record, locate=va_locate, fetch=va_fetch)

BATCH13 = (ROMANIA, SLOVAKIA, VIRGINIA)
