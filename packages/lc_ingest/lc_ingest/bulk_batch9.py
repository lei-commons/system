"""Registers approved by the owner on 2026-12-22, on trial first (docs/source-trials.md). Unlike batches 7 and 8 these are
fetched by the daily job through the gateway; the owner downloaded one copy of each so the layouts could be read
before building (the session never downloads). Columns are read by name, and a file without one stops the run with
the column names it has, never a value.

- Lithuania (Registrų centras, Register of Legal Entities raw data, CC BY 4.0): two pipe-separated CSVs, the
  registered legal entities and the deregistered ones, found each day on the open-data page by their names
  (JAR_IREGISTRUOTI, JAR_ISREGISTRUOTI). The registered file already carries each entity's address (identical to
  JAR_ADRESAI, checked 2026-12-22), so the address file isn't fetched. Individual enterprises (IĮ, one person's
  business), general and limited partnerships (TŪB, KŪB) and family homes (šeimyna) are people and are skipped;
  so is a Lithuanian legal person's branch or representative office (form codes not ending in 0: part of its
  parent's record). A foreign legal person's branch or office is kept, without a jurisdiction or an incorporation
  date. No GLEIF code is confirmed in the repository for the register, so IDs are minted under LT-JAR.
- Moldova (Agenția Servicii Publice, State Register of legal units, dataset.gov.md 11736; open data under the
  Open Definition 2.1, as the portal states): the newest "Informații la data de" workbook, found through the
  portal's CKAN catalogue. Only the IDNO, registration date, full name, legal form, address and liquidation date
  are read: the leaders' and founders' columns are never read. Individual enterprises, peasant (farmer) households,
  general and limited partnerships are people and are skipped, and so are branches of Moldovan units. A row
  without a 13-digit IDNO (units from before the IDNO) is skipped. Minted under MD-IDNO.
- Québec (Registraire des entreprises, données ouvertes, CC BY-NC-SA 4.0: non-commercial, carried under the
  constitution's Article 8): the monthly ZIP of six CSVs, found through Données Québec's CKAN catalogue. Entreprise
  holds the register's data and Nom the names (joined by NEQ); DomaineValeur gives the codes' words, so legal
  forms, statuses and legal regimes are the register's own. Individual enterprises (IND), general, limited and
  undeclared partnerships (SENC, SENCRL, SEC, SEP) and groups of persons (AUG) are people and are skipped before
  any name or address is read. The files on establishments, mergers and continuations aren't read. Minted under
  CA-QC-NEQ (no GLEIF code is confirmed in the repository).
- Colombia (RUES, the chambers of commerce's register, datos.gov.co c82u-588k, CC BY-SA 4.0): the Socrata export,
  asked only for legal persons and non-profits (categoría de matrícula 01) and only for the entity's own columns:
  natural persons' names and identity numbers, and the legal representative's name and identity number, are never
  requested. A company has one matrícula per chamber it has been domiciled in, so rows are grouped by NIT: one
  entity per valid NIT (9 digits, 8 or 9 first, the DIAN check digit right), its active matrícula preferred. A row
  with no valid NIT is minted under its chamber and matrícula (CO-RUES), never merged on a guess: at worst one
  company is listed twice, never two companies as one. A row identified by a personal document (cédula,
  passport, ...) is skipped.
"""

from __future__ import annotations

import csv
import io
import re
import urllib.parse
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from lc_core.directory_id import mint

from .bulk import Profile, _clean, plain_csv, require_columns
from .bulk_batch3 import _address, xlsx_rows
from .gleif import Skip

DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _date(value) -> str | None:
    """A date the register gives (YYYY-MM-DD or YYYYMMDD), or None for one that can't be right (before 1600 or after
    today, or a placeholder such as 9999-12-31)."""
    value = _clean(value)
    if re.fullmatch(r"\d{8}", value):
        value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
    value = value[:10]
    return value if DATE.fullmatch(value) and "1600-01-01" <= value <= _today() else None


def _page_links(gateway, page: str) -> list:
    """Every link on a public HTML page, as absolute URLs."""
    conn, resp = gateway.open(page)
    try:
        html = resp.read(4 << 20).decode("utf-8", errors="replace")
    finally:
        conn.close()
    hrefs = re.findall(r"""href\s*=\s*["']([^"']+)["']""", html, re.I)
    return [urllib.parse.urljoin(page, h.replace("&amp;", "&").strip()) for h in hrefs]


@dataclass(frozen=True)
class DailyProfile(Profile):
    """A register published every day: one run per day (Profile's default is one per ISO week)."""

    def key(self, today: date) -> str:
        return today.isoformat()


# ---- Lithuania: Registrų centras, Register of Legal Entities (JAR) raw data ----

LT_PAGE = "https://www.registrucentras.lt/atviri-duomenys-ir-statistika/jar-pirminiai-duomenys-raw-data"
LT_HOSTS = {"www.registrucentras.lt", "registrucentras.lt"}
LT_COLUMNS = ("ja_kodas", "ja_pavadinimas", "adresas", "ja_reg_data", "form_kodas", "form_pavadinimas")
LT_PEOPLE = {"810", "210", "220", "730"}  # individuali įmonė, tikroji and komanditinė ūkinė bendrija, šeimyna
LT_FOREIGN = {"490", "520"}  # a foreign legal person's branch, its representative office
LT_FORMS = {  # reviewed (2026-12-22): every form code ending in 0 in both files, kept as legal persons
    "110", "120", "130", "140", "150", "160", "170", "230", "240", "250", "260", "270", "310", "320", "330", "340",
    "350", "360", "370", "410", "430", "490", "510", "520", "530", "570", "580", "590", "600", "620", "630", "640",
    "650", "660", "680", "690", "700", "710", "720", "760", "820", "840", "850", "860", "870", "910", "920", "930",
    "940", "950", "960", "975",
}
LT_NUMBER = re.compile(r"\d{9}")
LT_POSTCODE = re.compile(r",?\s*(LT-\d{5})\s*$")
LT_DEREGISTERED = "Išregistruotas"  # the register's word for a legal person removed from it


def lt_link(name: str):
    """The CSV of ``name`` (JAR_IREGISTRUOTI, ...), found on the open-data page; asked after the gate."""
    def url(gateway):
        links = _page_links(gateway, LT_PAGE)
        found = sorted({u for u in links if name.lower() in u.lower() and "csv" in u.lower()
                        and not re.search(r"\.xlsx?($|[?&#])", u.lower())})
        if len(found) != 1:
            jar = sorted({u for u in links if "jar" in u.lower()})[:12]
            raise ValueError(f"expected one CSV link for {name} on the open-data page, found {len(found)} "
                             f"(links naming JAR: {jar})")
        host = urllib.parse.urlparse(found[0]).hostname or ""
        if host not in LT_HOSTS:
            raise ValueError(f"the {name} file is served from an unexpected host: {host}")
        return found[0]
    return url


def lt_read(binary_file):
    rows = csv.DictReader(io.TextIOWrapper(binary_file, encoding="utf-8-sig", newline=""), delimiter="|")
    require_columns(rows, LT_COLUMNS, "the JAR file")
    yield from rows


def lt_address(text: str) -> dict | None:
    text = _clean(text)
    if not text:
        return None
    m = LT_POSTCODE.search(text)
    postcode = m.group(1) if m else ""
    rest = text[:m.start()].strip(" ,") if m else text
    if "," in rest:
        return _address(addressLines=[rest], postalCode=postcode, country="LT")
    return _address(city=rest, postalCode=postcode, country="LT")


def lt_record(row: dict) -> dict:
    code = _clean(row.get("form_kodas"))
    if code in LT_PEOPLE:
        raise Skip("an individual enterprise, partnership or family home (people)")
    if not code.isdigit() or not code.endswith("0"):
        raise Skip("a branch or representative office of a Lithuanian legal person (part of its parent)")
    if code not in LT_FORMS:
        raise Skip(f"legal form not reviewed: {code}")
    number, name = _clean(row.get("ja_kodas")), _clean(row.get("ja_pavadinimas"))
    if not LT_NUMBER.fullmatch(number) or not name:
        raise Skip("no code or name")
    foreign = code in LT_FOREIGN
    deregistered = "isreg_data" in row
    return {
        "directoryId": mint("LT", "LT-JAR", number),
        "legalName": name,
        "legalForm": _clean(row.get("form_pavadinimas")) or None,
        "legalJurisdiction": None if foreign else "LT",
        "registrationAuthority": "LT-JAR",
        "registrationNumber": number,
        "legalStatus": LT_DEREGISTERED if deregistered else (_clean(row.get("stat_pavadinimas")) or None),
        # A foreign legal person's date is its branch's registration in Lithuania, not its incorporation.
        "incorporationDate": None if foreign else _date(row.get("ja_reg_data")),
        "dissolutionDate": _date(row.get("isreg_data")) if deregistered else None,
        "legalAddress": lt_address(row.get("adresas")),
        "recordMode": "mirror",
    }


LITHUANIA = DailyProfile(
    source="lt-jar", job="ingest-lt", store="lt-jar", filename="lt-jar", extension=".csv", file_url=LT_PAGE,
    guard_names=True, ra="LT-JAR", read=lt_read, mapper=lt_record,
    parts=(("registered", lt_link("JAR_IREGISTRUOTI")), ("deregistered", lt_link("JAR_ISREGISTRUOTI"))))


# ---- Moldova: Agenția Servicii Publice, State Register of legal units (dataset.gov.md 11736) ----

MD_PACKAGE = ("https://dataset.gov.md/api/3/action/package_show?id="
              "11736-date-din-registrul-de-stat-al-unitatilor-de-drept-privind-intreprinderile-inregistrate-in-repu")
MD_HOST = "dataset.gov.md"
MD_COLUMNS = {  # field: the header's words (compared loosely); the leaders' and founders' columns are never read
    "idno": "idno/ cod fiscal", "registered": "data înregistrării", "name": "denumirea completă",
    "form": "forma org./jurid.", "address": "adresa", "liquidated": "data lichidării",
}
MD_PEOPLE = {"Întreprindere individuală", "Întreprindere individuală în agricultură (gospodăria ţărănească, de fermier)",
             "Societate în nume colectiv", "Societate în comandită"}
MD_BRANCHES = {"Sucursala întreprinderii rezidente", "Alte subdiviziuni"}  # parts of a Moldovan unit
MD_FOREIGN = {"Sucursala întreprinderii nerezidente străine", "Reprezentanţa întreprinderii nerezidente străine"}
MD_FORMS = {  # reviewed (2026-12-22), kept as legal persons
    "Societate cu răspundere limitată", "Societate pe acţiuni de tip închis", "Alte forme de asociaţii",
    "Cooperativă de producţie (inclusiv agricole)", "Întreprindere de stat", "Cooperativă de consum (inclusiv prestarea serviciilor)",
    "Întreprindere municipală", "Societate pe acţiuni de tip deschis", "Instituţie publică", "Cooperative de întreprinzător",
    "Societate pe acţiuni", "Asociaţia gospodăriilor ţărăneşti (de fermieri)", "Întreprindere de arendă", "Asociaţie",
    "Colhoz", "Instituţie privată", "Alte organizaţii necomerciale", "Cooperative mixte", "Întreprindere intergospodărească",
    "Concern", "Instituţie", "Uniuni de persoane juridice", "Uniune", "Mişcare obştească", "Alte întreprinderi",
    "Asociaţie obştească", "Întreprinderea cooperatistă(cooperaţiei de consum)", "Organizaţie necomercială",
    "Alte uniuni de întreprinderi", *MD_FOREIGN,
}
MD_IDNO = re.compile(r"\d{13}")
MD_POSTCODE = re.compile(r"^(MD-\d{4})\s*,?\s*")
MD_REGISTERED, MD_LIQUIDATED = "Înregistrată", "Lichidată"  # built from the liquidation date (no status column)
MD_DATED = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
MD_FILE_DATED = re.compile(r"(\d{4})[._-](\d{2})[._-](\d{2})")


def md_locate(gateway):
    """The newest workbook in the catalogue: (its date, e.g. 2026-12-21, and its URL)."""
    resources = gateway.get_json(MD_PACKAGE)["result"]["resources"]
    dated = []
    for r in resources:
        url = (r.get("url") or "").strip()
        if not url.lower().split("?")[0].endswith(".xlsx") and (r.get("format") or "").upper() != "XLSX":
            continue
        m = MD_DATED.search(r.get("name") or "")
        found = f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else None
        if not found:
            m = MD_FILE_DATED.search(url.rsplit("/", 1)[-1])
            found = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None
        if found and DATE.fullmatch(found):
            dated.append((found, url))
    if not dated:
        raise ValueError(f"no dated workbook in the Moldova dataset ({len(resources)} resources: "
                         f"{[(r.get('name'), r.get('format')) for r in resources][:10]})")
    key, url = max(dated)
    if url.startswith(f"http://{MD_HOST}/"):
        url = "https://" + url[len("http://"):]
    if not url.startswith(f"https://{MD_HOST}/"):
        raise ValueError(f"the Moldova workbook is served from an unexpected place: {url[:120]}")
    return key, url


def _loose(text) -> str:
    return re.sub(r"\s+", " ", _clean(text)).casefold()


def md_read(binary_file):
    """The register's rows as {field: text}, one per IDNO: a repeated IDNO keeps the row not liquidated (else the
    latest registered). Rows without a 13-digit IDNO pass through, for the mapper to count."""
    rows = xlsx_rows(binary_file.read())
    index = None
    for values in rows:
        loose = [_loose(v) for v in values]
        if MD_COLUMNS["idno"] in loose:
            missing = [w for w in MD_COLUMNS.values() if w not in loose]
            if missing:
                raise ValueError(f"the Moldova workbook: missing columns {missing}; it has {values[:12]}")
            index = {field: loose.index(words) for field, words in MD_COLUMNS.items()}
            break
    if index is None:
        raise ValueError("the Moldova workbook has no header row naming the IDNO column")
    best = {}
    for values in rows:
        row = {field: (values[i] if i < len(values) else "") for field, i in index.items()}
        idno = _clean(row["idno"])
        if not MD_IDNO.fullmatch(idno):
            yield row
            continue
        seen = best.get(idno)
        if seen is None or _md_rank(row) > _md_rank(seen):
            best[idno] = row
    yield from best.values()


def _md_rank(row: dict):
    """Of rows repeating an IDNO, the one to keep: not liquidated first, then the latest registered."""
    return (not _clean(row.get("liquidated")), _md_date(row.get("registered")) or "")


def _md_date(value) -> str | None:
    """An Excel serial day number or a dd.mm.yyyy date, as YYYY-MM-DD."""
    value = _clean(value)
    if re.fullmatch(r"\d+(\.0+)?", value):
        days = int(float(value))
        return _date((date(1899, 12, 30) + timedelta(days=days)).isoformat()) if 1 < days < 100000 else None
    m = MD_DATED.fullmatch(value)
    return _date(f"{m.group(3)}-{m.group(2)}-{m.group(1)}") if m else _date(value)


def md_record(row: dict) -> dict:
    form = _clean(row.get("form"))
    if form in MD_PEOPLE:
        raise Skip("an individual enterprise, peasant household or partnership (people)")
    if form in MD_BRANCHES:
        raise Skip("a branch of a Moldovan unit (part of its parent)")
    if form not in MD_FORMS:
        raise Skip(f"legal form not reviewed: {form or 'none'}")
    idno, name = _clean(row.get("idno")), _clean(row.get("name"))
    if not MD_IDNO.fullmatch(idno):
        raise Skip("no 13-digit IDNO")
    if not name:
        raise Skip("no name")
    foreign = form in MD_FOREIGN
    liquidated = _md_date(row.get("liquidated"))
    address = _clean(row.get("address"))
    m = MD_POSTCODE.match(address)
    postcode, line = (m.group(1), address[m.end():].strip(" ,")) if m else ("", address)
    return {
        "directoryId": mint("MD", "MD-IDNO", idno),
        "legalName": name,
        "legalForm": form,
        "legalJurisdiction": None if foreign else "MD",
        "registrationAuthority": "MD-ASP",
        "registrationNumber": idno,
        "legalStatus": MD_LIQUIDATED if _clean(row.get("liquidated")) else MD_REGISTERED,
        # A foreign enterprise's date is its branch's registration in Moldova, not its incorporation.
        "incorporationDate": None if foreign else _md_date(row.get("registered")),
        "dissolutionDate": liquidated,
        "legalAddress": _address(addressLines=[line] if line else [], postalCode=postcode, country="MD")
        if line or postcode else None,
        "recordMode": "mirror",
    }


MOLDOVA = Profile(
    source="md-asp", job="ingest-md", store="md-asp", filename="md-asp", extension=".xlsx", file_url=MD_PACKAGE,
    guard_names=True, ra="MD-IDNO", read=md_read, mapper=md_record, locate=md_locate)


# ---- Québec: Registraire des entreprises, données ouvertes (Données Québec) ----

QC_PACKAGE = "https://www.donneesquebec.ca/recherche/api/3/action/package_show?id=registre-des-entreprises"
QC_HOST = "www.donneesquebec.ca"
QC_PEOPLE = {"IND", "SENC", "SENCRL", "SEC", "SEP", "AUG"}  # individual enterprise, partnerships, groups of persons
QC_FORMS = {"CIE", "APE", "ASS", "COP", "MUT", "SOC", "SYC", "SYP", "SMU", "AU"}  # reviewed (2026-12-22)
QC_NOT_YET = {"AI"}  # avis d'intention de constitution: not yet constituted
QC_NEQ = re.compile(r"\d{10}")
QC_POSTCODE = re.compile(r"[A-Z]\d[A-Z] ?\d[A-Z]\d")
QC_BANKRUPT = "en faillite"  # appended to the status word when the register's bankruptcy flag (IND_FAIL) is set
QC_ELSEWHERE = "(constituée hors Québec)"  # appended to a deletion's word when the company was constituted elsewhere
QC_ENTREPRISE = ("NEQ", "IND_FAIL", "DAT_IMMAT", "COD_REGIM_JURI", "COD_STAT_IMMAT", "COD_FORME_JURI",
                 "DAT_STAT_IMMAT", "DAT_CONSTI", "ADR_DOMCL_ADR_DISP", "ADR_DOMCL_LIGN1_ADR", "ADR_DOMCL_LIGN2_ADR",
                 "ADR_DOMCL_LIGN3_ADR", "ADR_DOMCL_LIGN4_ADR")
QC_NOM = ("NEQ", "NOM_ASSUJ", "NOM_ASSUJ_LANG_ETRNG", "STAT_NOM", "TYP_NOM_ASSUJ", "DAT_INIT_NOM_ASSUJ",
          "DAT_FIN_NOM_ASSUJ")
QC_PROVINCES = {  # the legal regime's words before " :" (DomaineValeur REGIM_JURI), as a jurisdiction
    "QUÉBEC": "CA-QC", "CANADA": "CA", "ONTARIO": "CA-ON", "COLOMBIE-BRITANNIQUE": "CA-BC", "ALBERTA": "CA-AB",
    "NOUVELLE-ÉCOSSE": "CA-NS", "NOUVEAU-BRUNSWICK": "CA-NB", "MANITOBA": "CA-MB", "SASKATCHEWAN": "CA-SK",
    "TERRE-NEUVE-ET-LABRADOR": "CA-NL", "TERRE-NEUVE": "CA-NL", "ÎLE-DU-PRINCE-ÉDOUARD": "CA-PE", "YUKON": "CA-YT",
    "TERRITOIRES DU NORD-OUEST": "CA-NT", "NUNAVUT": "CA-NU",
}
QC_DELETED = {"RO", "RD", "RX"}  # radiée (d'office, sur demande, d'office article 59)
_SEP = "\x1f"


def qc_locate(gateway):
    """The current ZIP in the catalogue: (its date, e.g. 2026-12-15, and its URL)."""
    resources = gateway.get_json(QC_PACKAGE)["result"]["resources"]
    zips = [r for r in resources if (r.get("format") or "").upper() == "ZIP"
            or (r.get("url") or "").lower().split("?")[0].endswith(".zip")]
    if len(zips) != 1:
        raise ValueError(f"expected one ZIP in the Québec register's dataset, found {len(zips)} "
                         f"({[(r.get('name'), r.get('format')) for r in resources][:10]})")
    url = zips[0]["url"].strip()
    if url.startswith(f"http://{QC_HOST}/"):
        url = "https://" + url[len("http://"):]
    if not url.startswith(f"https://{QC_HOST}/"):
        raise ValueError(f"the Québec register is served from an unexpected place: {url[:120]}")
    stamp = _clean(zips[0].get("last_modified") or zips[0].get("metadata_modified") or zips[0].get("created"))[:10]
    if not DATE.fullmatch(stamp):
        raise ValueError("the Québec ZIP's catalogue entry has no date")
    return stamp, url


def _member(z: zipfile.ZipFile, name: str) -> str:
    found = [n for n in z.namelist() if n.rsplit("/", 1)[-1].lower() == name.lower()]
    if len(found) != 1:
        raise ValueError(f"expected one {name} in the Québec ZIP, found {z.namelist()[:10]}")
    return found[0]


def _qc_rows(z, name, columns):
    with z.open(_member(z, name)) as raw:
        rows = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig", newline=""))
        require_columns(rows, columns, name)
        yield from rows


def _qc_names(z, keep: set) -> dict:
    """NEQ -> the legal name and other names joined by _SEP, for the kept NEQs only (Nom.csv)."""
    best, others = {}, {}
    for r in _qc_rows(z, "Nom.csv", QC_NOM):
        neq = _clean(r["NEQ"])
        if not neq.isdigit() or int(neq) not in keep:
            continue
        n = int(neq)
        name, status, kind = _clean(r["NOM_ASSUJ"]), _clean(r["STAT_NOM"]), _clean(r["TYP_NOM_ASSUJ"])
        if not name:
            continue
        foreign = _clean(r["NOM_ASSUJ_LANG_ETRNG"])
        if kind in ("M", "N") and status in ("V", "A"):
            # current (V) before earlier (A); among current the latest begun, among earlier the latest ended
            rank = (status == "V", _clean(r["DAT_INIT_NOM_ASSUJ"]) if status == "V" else _clean(r["DAT_FIN_NOM_ASSUJ"]))
            if n not in best or rank > best[n][0]:
                best[n] = (rank, name, foreign)
        elif status == "V":  # another name in use, or a version of the name
            others.setdefault(n, set()).update(x for x in (name, foreign) if x)
    out = {}
    for n, (rank, name, foreign) in best.items():
        rest = (others.pop(n, set()) | ({foreign} if foreign and rank[0] else set())) - {name}
        out[n] = _SEP.join([name, *sorted(rest)])
    return out


def qc_read(binary_file):
    """The register's enterprises, each with its names and the code words, as one row each. People's businesses
    yield only their NEQ and form (the mapper counts them): no name or address of theirs is read."""
    with zipfile.ZipFile(binary_file) as z:
        words = {}
        for r in _qc_rows(z, "DomaineValeur.csv", ("TYP_DOM_VAL", "COD_DOM_VAL", "VAL_DOM_FRAN")):
            words.setdefault(_clean(r["TYP_DOM_VAL"]), {})[_clean(r["COD_DOM_VAL"])] = _clean(r["VAL_DOM_FRAN"])
        keep = set()
        for r in _qc_rows(z, "Entreprise.csv", QC_ENTREPRISE):
            neq = _clean(r["NEQ"])
            if neq.isdigit() and _clean(r["COD_FORME_JURI"]) not in QC_PEOPLE:
                keep.add(int(neq))
        names = _qc_names(z, keep)
        del keep
        forms, statuses, regimes = (words.get(k, {}) for k in ("FORM_JURI", "STAT_IMMAT", "REGIM_JURI"))
        for r in _qc_rows(z, "Entreprise.csv", QC_ENTREPRISE):
            form = _clean(r["COD_FORME_JURI"])
            neq = _clean(r["NEQ"])
            if form in QC_PEOPLE:
                yield {"neq": neq, "form": form}
                continue
            status = _clean(r["COD_STAT_IMMAT"])
            regime = regimes.get(_clean(r["COD_REGIM_JURI"]), "")
            yield {"neq": neq, "form": form, "formText": forms.get(form, ""), "status": status,
                   "statusText": statuses.get(status, status), "bankrupt": _clean(r["IND_FAIL"]) == "O",
                   "regime": regime, "constituted": r["DAT_CONSTI"], "statusDate": r["DAT_STAT_IMMAT"],
                   "names": names.get(int(neq), "") if neq.isdigit() else "",
                   "hidden": _clean(r["ADR_DOMCL_ADR_DISP"]) == "O",
                   "lines": [_clean(r[f"ADR_DOMCL_LIGN{i}_ADR"]) for i in range(1, 5)]}


def qc_jurisdiction(regime: str) -> str | None:
    head = _clean(regime).split(":", 1)
    return QC_PROVINCES.get(head[0].strip().upper()) if len(head) == 2 else None


def qc_address(lines: list) -> dict | None:
    lines = [x for x in lines if x]
    if not lines:
        return None
    postcode = ""
    if QC_POSTCODE.fullmatch(lines[-1].upper()):
        postcode = lines.pop().upper().replace(" ", "")
        postcode = f"{postcode[:3]} {postcode[3:]}"
    return _address(addressLines=lines, postalCode=postcode, country="CA" if postcode else "")


def qc_record(row: dict) -> dict:
    form = row.get("form", "")
    if form in QC_PEOPLE:
        raise Skip("an individual enterprise, partnership or group of persons (people)")
    if form not in QC_FORMS:
        raise Skip(f"legal form not reviewed: {form or 'none'}")
    if row.get("status") in QC_NOT_YET:
        raise Skip("a notice of intention to constitute (not yet constituted)")
    neq = _clean(row.get("neq"))
    names = [n for n in (row.get("names") or "").split(_SEP) if n]
    if not QC_NEQ.fullmatch(neq):
        raise Skip("no NEQ")
    if not names:
        raise Skip("no name")
    jurisdiction = qc_jurisdiction(row.get("regime", ""))
    deleted = row.get("status") in QC_DELETED
    # A company constituted outside Québec that is struck from its register has left Québec, not ceased to exist.
    # (Its legal regime names a law other than Québec's; a record with no regime is read as Québec's.)
    regime = _clean(row.get("regime", "")).upper()
    elsewhere = deleted and bool(regime) and not regime.startswith("QUÉBEC")
    status = row.get("statusText") or None
    if status and elsewhere:
        status = f"{status} {QC_ELSEWHERE}"
    if status and row.get("bankrupt"):
        status = f"{status}: {QC_BANKRUPT}"
    return {
        "directoryId": mint("CA", "CA-QC-NEQ", neq),
        "legalName": names[0],
        "otherNames": names[1:],
        "legalForm": row.get("formText") or form,
        "legalJurisdiction": jurisdiction,
        "registrationAuthority": "CA-QC-REQ",
        "registrationNumber": neq,
        "legalStatus": status,
        "incorporationDate": _date(row.get("constituted")),
        "dissolutionDate": _date(row.get("statusDate")) if deleted and not elsewhere else None,
        "legalAddress": None if row.get("hidden") else qc_address(list(row.get("lines") or [])),
        "recordMode": "mirror",
    }


QUEBEC = Profile(
    source="ca-qc-req", job="ingest-qc", store="ca-qc-req", filename="ca-qc-req", extension=".zip",
    file_url=QC_PACKAGE, guard_names=True, ra="CA-QC-NEQ", read=qc_read, mapper=qc_record, locate=qc_locate)


# ---- Colombia: RUES (datos.gov.co c82u-588k) ----

CO_FIELDS = ["codigo_camara", "camara_comercio", "matricula", "razon_social", "sigla", "clase_identificacion", "nit",
             "digito_verificacion", "cod_ciiu_act_econ_pri", "fecha_matricula", "fecha_cancelacion",
             "organizacion_juridica", "estado_matricula", "codigo_categoria_matricula"]
CO_URL = "https://www.datos.gov.co/resource/c82u-588k.csv?" + urllib.parse.urlencode(
    {"$select": ",".join(CO_FIELDS), "$where": "codigo_categoria_matricula='01'",
     "$order": "nit,codigo_camara,matricula", "$limit": "20000000"}, safe="$,()':")
CO_NIT = re.compile(r"[89]\d{8}")
CO_WEIGHTS = (3, 7, 13, 17, 19, 23, 29, 37, 41, 43, 47, 53, 59, 67, 71)
CO_PERSONAL_IDS = ("CEDULA", "PASAPORTE", "TARJETA", "PERMISO", "REGISTRO CIVIL")  # a person's document
CO_FOREIGN = {"SOCIEDAD EXTRANJERA"}
CO_ACTIVE = "ACTIVA"
CO_MOVED = "TRASLADO"  # a matrícula opened or closed because the company moved to another chamber


def co_check_digit(nit: str) -> int:
    """DIAN's check digit for a NIT."""
    total = sum(int(d) * CO_WEIGHTS[i] for i, d in enumerate(reversed(nit)))
    rest = total % 11
    return rest if rest < 2 else 11 - rest


def co_valid_nit(row: dict) -> str:
    """The row's NIT if it is a legal person's (9 digits, 8 or 9 first) with the right check digit, else ''."""
    nit, check = _clean(row.get("nit")), _clean(row.get("digito_verificacion"))
    return nit if CO_NIT.fullmatch(nit) and check.isdigit() and co_check_digit(nit) == int(check) else ""


def _co_rank(row: dict):
    """The matrícula to keep of a company's several: an active one first, then the latest registered."""
    return (_clean(row.get("estado_matricula")).upper() == CO_ACTIVE, _clean(row.get("fecha_matricula")))


def co_read(binary_file):
    """One row per NIT (the export is ordered by NIT): its best matrícula, with the earliest registration date and
    how many chambers list it. Rows without a valid NIT pass through one by one, for their own chamber's ID."""
    seen, group, last = set(), [], None

    def flush():
        best = max(group, key=_co_rank)
        dates = sorted(_clean(r.get("fecha_matricula")) for r in group if _clean(r.get("fecha_matricula")))
        return {**best, "_first_registered": dates[0] if dates else "", "_matriculas": len(group)}

    for row in plain_csv(columns=CO_FIELDS)(binary_file):
        nit = co_valid_nit(row)
        if not nit:
            yield row
            continue
        if nit != last:
            if group:
                yield flush()
            if nit in seen:  # the export wasn't in NIT order after all: never two records for one NIT
                yield {**row, "_out_of_order": True}
                group, last = [], None
                continue
            seen.add(nit)
            group, last = [], nit
        group.append(row)
    if group:
        yield flush()


def co_record(row: dict) -> dict:
    if row.get("_out_of_order"):
        raise Skip("a NIT repeated out of order in the export")
    kind = _clean(row.get("organizacion_juridica")).upper()
    if kind == "PERSONA NATURAL" or _clean(row.get("codigo_categoria_matricula")) != "01":
        raise Skip("a natural person or not a principal legal person")
    if any(_clean(row.get("clase_identificacion")).upper().startswith(p) for p in CO_PERSONAL_IDS):
        raise Skip("identified by a personal document")
    name = _clean(row.get("razon_social"))
    if not name:
        raise Skip("no name")
    nit = co_valid_nit(row)
    chamber, matricula = _clean(row.get("codigo_camara")), _clean(row.get("matricula")).lstrip("0")
    if not nit and not (chamber.isdigit() and matricula.isdigit()):
        raise Skip("no valid NIT and no chamber and matrícula")
    status = _clean(row.get("estado_matricula")) or None
    word = (status or "").upper()
    moved = CO_MOVED in word
    # The first matrícula's date; a lone matrícula opened by a move dates the move, not the company.
    lone = not nit or row.get("_matriculas", 1) == 1
    first = None if moved and lone else _date(row.get("_first_registered") if nit else row.get("fecha_matricula"))
    sigla = _clean(row.get("sigla"))
    ciiu = _clean(row.get("cod_ciiu_act_econ_pri"))
    number = nit or f"{chamber}-{matricula}"
    return {
        "directoryId": mint("CO", "CO-NIT", nit) if nit else mint("CO", "CO-RUES", number),
        "legalName": name,
        "otherNames": [sigla] if sigla and sigla != name else [],
        "legalForm": _clean(row.get("organizacion_juridica")) or None,
        "legalJurisdiction": None if kind in CO_FOREIGN else "CO",
        "registrationAuthority": "CO-RUES",
        "registrationNumber": number,
        "legalStatus": status,
        "incorporationDate": first,
        # A matrícula closed because the company moved doesn't date an end: it lives on in the other chamber.
        "dissolutionDate": _date(row.get("fecha_cancelacion")) if "CANCELADA" in word and not moved else None,
        "industryCodes": [ciiu] if ciiu.isdigit() else [],
        "legalAddress": {"country": "CO"},
        "recordMode": "mirror",
    }


COLOMBIA = Profile(
    source="co-rues", job="ingest-co-rues", store="co-rues", filename="co-rues", extension=".csv", file_url=CO_URL,
    guard_names=True, ra="CO-NIT", read=co_read, mapper=co_record)

BATCH9 = (LITHUANIA, MOLDOVA, QUEBEC, COLOMBIA)
