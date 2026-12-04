"""Bulk registers approved by the owner on 2026-11-26, batch 4, on trial first (docs/source-trials.md).

As in batch 3, the layouts come from the publishers' documentation, never from a downloaded file, so columns are
read by name (``Columns``) and the first trial run says what the file really holds.

- Peru (SUNAT, padrón reducido del RUC): the daily ZIP of every taxpayer, one pipe-separated text file. Only
  RUCs starting 20 (legal persons: companies, associations, foundations, the state's own bodies) are kept. RUC 10
  and 15 rows are natural persons, and 17 is a non-domiciled person: they are skipped at the first step, before
  any field is mapped. Kept of a legal person: its RUC, name, taxpayer status and fiscal address (street,
  number, interior, block and lot, department from the UBIGEO code). The file's names can hold
  bare double quotes, so it is read with quotes as plain characters, and a few hold a "|", which shifts the
  row's columns: such a row is skipped (3 of 2,383,323 in the first trial run).
- Pennsylvania (Department of State, "Registered Businesses in PA - Current by County", data.pa.gov xvd7-5r2c,
  public domain; the owner's suggestion and approval, 2026-12-03): one row per officer of each business, with the
  officer's names. The export asks only for the business's fields, so no officer's name or role is ever requested
  or downloaded; the job groups the rows by filing number. A business's address is kept only when every one of its rows gives the
  same address (an officer's own address can't slip in). 1753-01-01, the database's "no date", is left empty.
"""

from __future__ import annotations

import re
import urllib.parse

from lc_core.directory_id import mint

from .bulk import Profile, _clean, plain_csv
from .bulk_batch3 import Columns, _address, table
from .gleif import Skip

# ---- Peru: SUNAT, padrón reducido del RUC ----

PE_COLUMNS = Columns(
    {"ruc": ("RUC",), "name": ("NOMBRE O RAZÓN SOCIAL", "NOMBRE O RAZON SOCIAL", "RAZON SOCIAL", "RAZÓN SOCIAL"),
     "status": ("ESTADO DEL CONTRIBUYENTE", "ESTADO")},
    {"ubigeo": ("UBIGEO",), "roadType": ("TIPO DE VÍA", "TIPO DE VIA"), "road": ("NOMBRE DE VÍA", "NOMBRE DE VIA"),
     "zoneCode": ("CÓDIGO DE ZONA", "CODIGO DE ZONA"), "zoneType": ("TIPO DE ZONA",),
     "number": ("NÚMERO", "NUMERO"), "interior": ("INTERIOR",), "lot": ("LOTE",),
     "flat": ("DEPARTAMENTO",), "block": ("MANZANA",), "km": ("KILÓMETRO", "KILOMETRO")})

# The first two digits of a UBIGEO code: Peru's departments (INEI).
PE_DEPARTMENTS = {
    "01": "Amazonas", "02": "Áncash", "03": "Apurímac", "04": "Arequipa", "05": "Ayacucho", "06": "Cajamarca",
    "07": "Callao", "08": "Cusco", "09": "Huancavelica", "10": "Huánuco", "11": "Ica", "12": "Junín",
    "13": "La Libertad", "14": "Lambayeque", "15": "Lima", "16": "Loreto", "17": "Madre de Dios", "18": "Moquegua",
    "19": "Pasco", "20": "Piura", "21": "Puno", "22": "San Martín", "23": "Tacna", "24": "Tumbes", "25": "Ucayali"}

BLANK = {"", "-", "--", "----"}


def _part(value) -> str:
    value = _clean(value)
    return "" if value in BLANK else value


def pe_record(row: dict) -> dict:
    ruc = _clean(row.get("ruc"))
    if not ruc.startswith("20"):
        raise Skip("natural person (RUC 10, 15 or 17)")
    if row.get("_misaligned"):
        raise Skip("a | inside a value shifted the row's columns")
    name = _clean(row.get("name"))
    if not re.fullmatch(r"20\d{9}", ruc) or not name:
        raise Skip("no number or name")
    street = " ".join(p for p in (_part(row.get("roadType")), _part(row.get("road"))) if p)
    line = ", ".join(p for p in (
        " ".join(p for p in (street, _part(row.get("number"))) if p),
        f"Int. {_part(row.get('interior'))}" if _part(row.get("interior")) else "",
        f"Dpto. {_part(row.get('flat'))}" if _part(row.get("flat")) else "",
        f"Mz. {_part(row.get('block'))}" if _part(row.get("block")) else "",
        f"Lt. {_part(row.get('lot'))}" if _part(row.get("lot")) else "",
        f"Km. {_part(row.get('km'))}" if _part(row.get("km")) else "",
        " ".join(p for p in (_part(row.get("zoneType")), _part(row.get("zoneCode"))) if p)) if p)
    ubigeo = _part(row.get("ubigeo"))
    return {
        "directoryId": mint("PE", "PE-RUC", ruc),
        "legalName": name,
        "legalJurisdiction": "PE",
        "registrationAuthority": "PE-SUNAT",
        "registrationNumber": ruc,
        "legalStatus": _part(row.get("status")) or None,
        "legalAddress": _address(addressLines=[line] if line else [],
                                 region=PE_DEPARTMENTS.get(ubigeo[:2], "") if re.fullmatch(r"\d{6}", ubigeo) else "",
                                 country="PE"),
        "recordMode": "mirror",
    }


PERU_SUNAT = Profile(
    source="pe-sunat-ruc", job="ingest-pe-ruc", store="pe-ruc", filename="pe-sunat-padron-reducido", extension=".zip",
    file_url="https://www2.sunat.gob.pe/padron_reducido_ruc.zip", guard_names=True, ra="PE-RUC",
    read=table(PE_COLUMNS, fallback_encoding="cp1252", literal_quotes=True, flag_misaligned=True), mapper=pe_record)

# ---- Pennsylvania: Department of State, Registered Businesses in PA (data.pa.gov, xvd7-5r2c) ----

PA_FORMS = {
    "Domestic Limited Liability Company", "Domestic Business Corporation", "Domestic Nonprofit Corporation",
    "Foreign Business Corporation", "Foreign Limited Liability Company", "Domestic Limited Partnership (LP/LLLP)",
    "Authority", "Domestic Credit Union", "Domestic Land Bank", "Domestic Financial Institution",
}
PA_NO_DATE = {"1753-01-01"}
_PA_ADDRESS = ("address_line1", "address_line2", "city", "state", "zip")
# The export asks only for the business's fields, in the dataset's own order (a plain export streams at once; the
# grouped query timed out on 2026-12-04). The job groups the rows by filing number: one row per business, the
# earliest creation date, and the address only when every row of the business agrees.
PA_FIELDS = ["filing_number", "business_name_source_", "typeofbusinessregistration", "creationdate", *_PA_ADDRESS]
PA_URL = "https://data.pa.gov/resource/xvd7-5r2c.csv?" + urllib.parse.urlencode(
    {"$select": ",".join(PA_FIELDS), "$order": ":id", "$limit": "20000000"}, safe="$,()':")
PA_CONFLICT = object()


def pa_read(binary_file):
    """One row per filing number, from the officers' rows (in the shape pa_record reads: *_lo and *_hi)."""
    businesses = {}
    for row in plain_csv(columns=PA_FIELDS)(binary_file):
        number = _clean(row.get("filing_number"))
        if not number:
            yield {"filing_number": "", "entity_name": _clean(row.get("business_name_source_")),
                   "entity_kind": _clean(row.get("typeofbusinessregistration"))}
            continue
        address = tuple(_clean(row.get(c)) for c in _PA_ADDRESS)
        name, kind, created = (_clean(row.get(c)) for c in ("business_name_source_", "typeofbusinessregistration",
                                                            "creationdate"))
        seen = businesses.get(number)
        if seen is None:
            businesses[number] = [name, kind, created, address]
            continue
        seen[0], seen[1] = max(seen[0], name), max(seen[1], kind)
        if created and (not seen[2] or created < seen[2]):
            seen[2] = created
        if seen[3] is not PA_CONFLICT and seen[3] != address:
            seen[3] = PA_CONFLICT
    for number in sorted(businesses):
        name, kind, created, address = businesses.pop(number)
        row = {"filing_number": number, "entity_name": name, "entity_kind": kind, "created": created}
        for i, c in enumerate(_PA_ADDRESS):
            row[f"{c}_lo"] = "" if address is PA_CONFLICT else address[i]
            row[f"{c}_hi"] = "(the rows differ)" if address is PA_CONFLICT else address[i]
        yield row


def pa_record(row: dict) -> dict:
    kind = _clean(row.get("entity_kind"))
    if kind not in PA_FORMS:
        raise Skip(f"entity type not reviewed: {kind or 'none'}")
    number, name = _clean(row.get("filing_number")), _clean(row.get("entity_name"))
    if not number or not name:
        raise Skip("no number or name")
    created = _clean(row.get("created"))[:10]
    same = all(_clean(row.get(f"{c}_lo")) == _clean(row.get(f"{c}_hi")) for c in _PA_ADDRESS)
    part = {c: _clean(row.get(f"{c}_lo")) for c in _PA_ADDRESS} if same else {}
    state = part.get("state", "").upper()
    return {
        "directoryId": mint("US", "RA000632", number),
        "legalName": name,
        "legalForm": kind,
        "legalJurisdiction": "US-PA" if kind.startswith("Domestic") or kind == "Authority" else None,
        "registrationAuthority": "US-PA-DOS",
        "registrationNumber": number,
        "legalStatus": "Active",  # the dataset lists current registrations only
        "incorporationDate": None if not created or created in PA_NO_DATE else created,
        "legalAddress": _address(addressLines=[x for x in (part.get("address_line1"), part.get("address_line2")) if x],
                                 city=part.get("city", "").upper(), region=state, postalCode=part.get("zip", ""),
                                 country="US" if state else "") if part else None,
        "recordMode": "mirror",
    }


PENNSYLVANIA = Profile(
    source="us-pa-dos", job="ingest-pa", store="us-pa", filename="us-pa-registered-businesses", extension=".csv",
    file_url=PA_URL, guard_names=True, ra="RA000632", read=pa_read, mapper=pa_record)

BATCH4 = (PERU_SUNAT, PENNSYLVANIA)
