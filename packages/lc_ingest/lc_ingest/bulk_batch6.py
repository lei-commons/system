"""Batch 6 (2026-12-05): Norway's register, Czechia's RES, and the US federal FDIC and NCUA lists, on trial first
(docs/source-trials.md). Each was approved by the owner (Norway 2026-11-16, the others 2026-12-05).

As in earlier batches, columns are read by name from what the publisher documents; the first trial run says what the
file really holds, and a mismatch names the columns, never values.

- Norway (Brønnøysund, Enhetsregisteret, NLOD 2.0): the nightly bulk CSV of every main unit. Sole proprietorships
  (ENK, a person) are skipped first. Contact columns (e-mail, telephone, mobile) are never read.
- Czechia (ČSÚ, Registr ekonomických subjektů, CC BY 4.0): the twice-monthly CSV, one row per IČO. Natural persons
  (legal forms 100-110, entrepreneurs and farmers) are skipped first; ceased persons carry no name anyway.
- US FDIC (BankFind, public domain): every insured institution, active and inactive, from the API in pages.
- US NCUA (quarterly call report data, public domain): the credit union information file (FOICU) of the newest
  quarter's ZIP.
"""

from __future__ import annotations

import io
import json
import re
from datetime import date

from lc_core.directory_id import mint

from .bulk import Profile, _clean
from .bulk_batch3 import Columns, _address, table
from .gleif import Skip

# ---- Norway: Brønnøysund Register Centre, Enhetsregisteret ----

NO_COLUMNS = Columns(
    {"number": ("organisasjonsnummer", "Organisasjonsnummer"), "name": ("navn", "Navn"),
     "form": ("organisasjonsform.kode", "Organisasjonsform kode", "organisasjonsform")},
    {"formText": ("organisasjonsform.beskrivelse", "Organisasjonsform beskrivelse"),
     "registered": ("registreringsdatoEnhetsregisteret", "Registreringsdato i Enhetsregisteret"),
     "founded": ("stiftelsesdato", "Stiftelsesdato"),
     "street": ("forretningsadresse.adresse", "Forretningsadresse adresse"),
     "postcode": ("forretningsadresse.postnummer", "Forretningsadresse postnummer"),
     "city": ("forretningsadresse.poststed", "Forretningsadresse poststed"),
     "countryCode": ("forretningsadresse.landkode", "Forretningsadresse landkode"),
     "industry": ("naeringskode1.kode", "Næringskode 1"),
     "bankrupt": ("konkurs", "Konkurs"), "winding": ("underAvvikling", "Under avvikling"),
     "forced": ("underTvangsavviklingEllerTvangsopplosning", "Under tvangsavvikling eller tvangsoppløsning")})
NO_PEOPLE = {"ENK"}  # enkeltpersonforetak: a person's business


def _truthy(value) -> bool:
    return _clean(value).lower() in ("true", "ja", "1", "j")


def no_record(row: dict) -> dict:
    form = _clean(row.get("form")).upper()
    if form in NO_PEOPLE:
        raise Skip("a sole proprietorship (a person)")
    number, name = _clean(row.get("number")).replace(" ", ""), _clean(row.get("name"))
    if not re.fullmatch(r"\d{9}", number) or not name:
        raise Skip("no number or name")
    status = ("Konkurs" if _truthy(row.get("bankrupt")) else
              "Under tvangsavvikling" if _truthy(row.get("forced")) else
              "Under avvikling" if _truthy(row.get("winding")) else "Registrert")
    street, industry = _clean(row.get("street")), _clean(row.get("industry"))
    country = _clean(row.get("countryCode")).upper() or "NO"
    return {
        "directoryId": mint("NO", "RA000472", number),
        "legalName": name,
        "legalForm": _clean(row.get("formText")) or form or None,
        "legalJurisdiction": "NO",
        "registrationAuthority": "NO-BRREG",
        "registrationNumber": number,
        "legalStatus": status,
        "incorporationDate": (_clean(row.get("founded")) or _clean(row.get("registered")))[:10] or None,
        "industryCodes": [industry] if industry else [],
        "legalAddress": _address(addressLines=[street] if street else [], city=_clean(row.get("city")).upper(),
                                 postalCode=_clean(row.get("postcode")), country=country)
        if street or row.get("city") else None,
        "recordMode": "mirror",
    }


NORWAY = Profile(
    source="no-brreg", job="ingest-no", store="no-brreg", filename="no-brreg-enheter", extension=".csv.gz",
    file_url="https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv", guard_names=True, ra="RA000472",
    read=table(NO_COLUMNS, fallback_encoding="utf-8"), mapper=no_record)


# ---- Czechia: Czech Statistical Office, Registr ekonomických subjektů ----

CZ_COLUMNS = Columns(
    {"ico": ("ICO",), "name": ("FIRMA",), "form": ("FORMA",)},
    {"founded": ("DDATVZN",), "ceased": ("DDATZAN",), "street": ("ULICE_TEXT",), "house": ("CDOM",),
     "orientation": ("COR",), "city": ("OBEC_TEXT",), "part": ("COBCE_TEXT",), "postcode": ("PSC",),
     "textAddress": ("TEXTADR",), "nace": ("NACE",)})


def _cz_person(form: str) -> bool:
    """Legal forms 100-110 are natural persons (entrepreneurs under the trade or other laws, farmers)."""
    return form.isdigit() and 100 <= int(form) <= 110


def cz_record(row: dict) -> dict:
    form = _clean(row.get("form"))
    if _cz_person(form):
        raise Skip("a natural person (legal form 100-110)")
    ico, name = _clean(row.get("ico")).zfill(8), _clean(row.get("name"))
    if not re.fullmatch(r"\d{8}", ico) or not name:
        raise Skip("no number or name")
    ceased = _clean(row.get("ceased"))[:10]
    street = " ".join(p for p in (_clean(row.get("street")) or _clean(row.get("part")),
                                  "/".join(p for p in (_clean(row.get("house")), _clean(row.get("orientation"))) if p))
                      if p)
    line = street or _clean(row.get("textAddress"))
    nace = _clean(row.get("nace"))
    return {
        "directoryId": mint("CZ", "CZ-ICO", ico),
        "legalName": name,
        "legalForm": f"Právní forma {form}" if form else None,
        "legalJurisdiction": "CZ",
        "registrationAuthority": "CZ-RES",
        "registrationNumber": ico,
        "legalStatus": "Zaniklý" if ceased else "Aktivní",
        "incorporationDate": _clean(row.get("founded"))[:10] or None,
        "dissolutionDate": ceased or None,
        "industryCodes": [nace] if nace else [],
        "legalAddress": _address(addressLines=[line] if line else [], city=_clean(row.get("city")),
                                 postalCode=_clean(row.get("postcode")), country="CZ") if line or row.get("city") else None,
        "recordMode": "mirror",
    }


CZECHIA_RES = Profile(
    source="cz-csu-res", job="ingest-cz-res", store="cz-res", filename="cz-res-data", extension=".csv",
    file_url="https://opendata.csu.gov.cz/soubory/od/od_org03/res_data.csv", guard_names=True, ra="CZ-ICO",
    read=table(CZ_COLUMNS, fallback_encoding="utf-8"), mapper=cz_record)


# ---- US: FDIC BankFind, insured institutions ----

FDIC_FIELDS = ("CERT", "NAME", "ACTIVE", "ADDRESS", "CITY", "STALP", "ZIP", "ESTYMD", "ENDEFYMD", "BKCLASS", "FED_RSSD")
FDIC_PAGE = 10_000
FDIC_URL = ("https://api.fdic.gov/banks/institutions?fields=" + ",".join(FDIC_FIELDS)
            + f"&sort_by=CERT&sort_order=ASC&limit={FDIC_PAGE}&offset={{offset}}")
FDIC_CLASS = {"N": "National bank", "SM": "State member bank", "NM": "State non-member bank",
              "SB": "Savings bank", "SA": "Savings association", "OI": "Insured branch of a foreign bank"}


def fdic_read(binary_file):
    """The institutions of one API page: rows as {field: value}."""
    doc = json.load(io.TextIOWrapper(binary_file, encoding="utf-8"))
    if not isinstance(doc, dict) or "data" not in doc or doc.get("error") or doc.get("errors"):
        # the first trial read no institution at all: say what came back (keys and the API's own message only)
        keys = sorted(doc)[:20] if isinstance(doc, dict) else type(doc).__name__
        message = str((doc.get("error") or doc.get("errors") or doc.get("message") or "") if isinstance(doc, dict) else "")[:200]
        raise ValueError(f"the FDIC API page has no data list (it holds {keys}{'; ' + message if message else ''})")
    for item in doc.get("data") or []:
        row = item.get("data") if isinstance(item, dict) and isinstance(item.get("data"), dict) else item
        if isinstance(row, dict):
            yield {k: "" if v is None else str(v) for k, v in row.items()}


def _mdy(value) -> str | None:
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", _clean(value))
    if m:
        return f"{m[3]}-{int(m[1]):02d}-{int(m[2]):02d}"
    value = _clean(value)[:10]
    return value if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) else None


def fdic_record(row: dict) -> dict:
    cert, name = _clean(row.get("CERT")), _clean(row.get("NAME"))
    if not cert.isdigit() or not name:
        raise Skip("no number or name")
    active = _clean(row.get("ACTIVE")) in ("1", "1.0", "true", "True")
    state = _clean(row.get("STALP")).upper()
    street = _clean(row.get("ADDRESS"))
    bank_class = _clean(row.get("BKCLASS")).upper()
    return {
        "directoryId": mint("US", "US-FDIC", cert),
        "legalName": name,
        "legalForm": FDIC_CLASS.get(bank_class, bank_class) or None,
        "legalJurisdiction": f"US-{state}" if len(state) == 2 else "US",
        "registrationAuthority": "US-FDIC",
        "registrationNumber": cert,
        "legalStatus": "Active" if active else "Inactive",
        "incorporationDate": _mdy(row.get("ESTYMD")),
        "dissolutionDate": None if active else _mdy(row.get("ENDEFYMD")),
        "legalAddress": _address(addressLines=[street] if street else [], city=_clean(row.get("CITY")).upper(),
                                 region=state, postalCode=_clean(row.get("ZIP")), country="US"),
        "recordMode": "mirror",
    }


FDIC = Profile(
    source="us-fdic-institutions", job="ingest-us-fdic", store="us-fdic", filename="us-fdic-institutions",
    extension=".json", file_url="", ra="US-FDIC", read=fdic_read, mapper=fdic_record,
    parts=tuple((f"page-{n + 1}", FDIC_URL.format(offset=n * FDIC_PAGE)) for n in range(5)))


# ---- US: NCUA, federally insured credit unions (call report data, FOICU) ----

NCUA_FILES = "https://ncua.gov/files/publications/analysis/"
NCUA_COLUMNS = Columns(
    {"number": ("CU_NUMBER", "CU_NUMBER "), "name": ("CU_NAME", "CU_NAME ")},
    {"street": ("STREET",), "city": ("CITY",), "state": ("STATE",), "zip": ("ZIP_CODE", "ZIP"),
     "type": ("CU_TYPE",), "rssd": ("RSSD",)})
NCUA_TYPES = {"1": "Federal credit union", "2": "Federally insured state credit union",
              "3": "Non-federally insured state credit union"}


def ncua_quarters(today: date, n: int = 5) -> list:
    """The last ``n`` quarter ends before today's quarter, newest first: [(year, month)]."""
    year, month = today.year, (today.month - 1) // 3 * 3
    out = []
    for _ in range(n):
        if month == 0:
            year, month = year - 1, 12
        out.append((year, month))
        month -= 3
    return out


def ncua_locate(gateway, today: date = None):
    """The newest quarter's call report ZIP (NCUA names them call-report-data-YYYY-MM.zip): (its key, its URL)."""
    tried = []
    for year, month in ncua_quarters(today or date.today()):
        url = f"{NCUA_FILES}call-report-data-{year}-{month:02d}.zip"
        try:
            conn, _ = gateway.open(url, method="HEAD")
            conn.close()
            return f"{year}-{month:02d}", url
        except Exception as exc:  # noqa: BLE001 - not published yet: try the quarter before
            tried.append(f"{year}-{month:02d}: {type(exc).__name__}")
    raise ValueError(f"no NCUA call report file found ({'; '.join(tried)})")


def ncua_record(row: dict) -> dict:
    number, name = _clean(row.get("number")), _clean(row.get("name"))
    if not number.isdigit() or not name:
        raise Skip("no number or name")
    state, street = _clean(row.get("state")).upper(), _clean(row.get("street"))
    return {
        "directoryId": mint("US", "US-NCUA", number),
        "legalName": name,
        "legalForm": NCUA_TYPES.get(_clean(row.get("type"))) or "Credit union",
        "legalJurisdiction": f"US-{state}" if len(state) == 2 else "US",
        "registrationAuthority": "US-NCUA",
        "registrationNumber": number,
        "legalStatus": "Active",  # the quarter's call reports: credit unions filing that quarter
        "legalAddress": _address(addressLines=[street] if street else [], city=_clean(row.get("city")).upper(),
                                 region=state, postalCode=_clean(row.get("zip")), country="US"),
        "recordMode": "mirror",
    }


NCUA = Profile(
    source="us-ncua-credit-unions", job="ingest-us-ncua", store="us-ncua", filename="us-ncua-call-report",
    extension=".zip", file_url="", ra="US-NCUA", read=table(NCUA_COLUMNS, member=r"^FOICU\.txt$"),
    mapper=ncua_record, locate=ncua_locate)

BATCH6 = (NORWAY, CZECHIA_RES, FDIC, NCUA)
