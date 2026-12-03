"""Bulk registers approved by the owner on 2026-12-03, batch 5, on trial first (docs/source-trials.md).

As in batches 3 and 4, the columns are read by name (``Columns``), from what the publisher documents, never from a
downloaded file; the first trial run says what the file really holds.

- Latvia (Uzņēmumu reģistrs, the Register of Enterprises; data.gov.lv dataset "uz", CC0-1.0, daily): one CSV of
  every legal subject on the register with its type, legal address, current name, registration number,
  registration date and the date it was removed from the register. Individual merchants (IK) are natural persons'
  businesses, named after the person, and farm and fishing holdings (ZEM, ZVS) are a person's holdings: all three
  are skipped at the first step, before any field is mapped. Only reviewed types are kept; the trial names any
  other.
"""

from __future__ import annotations

from lc_core.directory_id import mint

from .bulk import Profile, _clean
from .bulk_batch3 import Columns, _address, table
from .gleif import Skip

# ---- Latvia: Register of Enterprises ----

LV_COLUMNS = Columns(
    {"number": ("regcode", "registration number", "reģistrācijas numurs"), "name": ("name", "nosaukums"),
     "type": ("type", "tips")},
    {"typeText": ("type_text",), "registered": ("registered", "reģistrēts"),
     "terminated": ("terminated", "izslēgts"), "address": ("address", "adrese"), "postcode": ("index", "pasta indekss")})

LV_PEOPLE = {"IK", "ZEM", "ZVS"}  # individual merchants, farm holdings, fishing holdings: people's businesses
LV_FORMS = {
    "SIA": "Limited liability company (SIA)", "AS": "Joint-stock company (AS)", "BDR": "Association (biedrība)",
    "NOD": "Foundation (nodibinājums)", "PS": "General partnership (PS)", "KS": "Limited partnership (KS)",
    "KB": "Cooperative society", "FIL": "Branch of a foreign merchant", "PAR": "Representative office of a foreign merchant",
    "REL": "Religious organisation", "RIE": "Religious institution", "ARB": "Arbitration court",
    "POL": "Political party", "ARHS": "Trade union", "PSV": "Political parties' association", "SAB": "Society",
    "UZN": "Enterprise (former)", "VU": "State enterprise", "PU": "Municipal enterprise", "EIG": "European economic interest grouping",
    "SE": "European company (SE)", "SCE": "European cooperative society",
}


def lv_record(row: dict) -> dict:
    kind = _clean(row.get("type")).upper()
    if kind in LV_PEOPLE:
        raise Skip("a person's business (individual merchant, farm or fishing holding)")
    if kind not in LV_FORMS:
        raise Skip(f"entity type not reviewed: {kind or 'none'}")
    number, name = _clean(row.get("number")), _clean(row.get("name"))
    if not number.isdigit() or not name:
        raise Skip("no number or name")
    terminated = _clean(row.get("terminated"))[:10]
    address = _clean(row.get("address"))
    return {
        "directoryId": mint("LV", "RA000423", number),
        "legalName": name,
        "legalForm": _clean(row.get("typeText")) or LV_FORMS[kind],
        "legalJurisdiction": "LV",
        "registrationAuthority": "LV-UR",
        "registrationNumber": number,
        "legalStatus": "Removed from the register" if terminated else "Registered",
        "incorporationDate": _clean(row.get("registered"))[:10] or None,
        "dissolutionDate": terminated or None,
        "legalAddress": _address(addressLines=[address] if address else [], postalCode=_clean(row.get("postcode")),
                                 country="LV") if address else None,
        "recordMode": "mirror",
    }


LATVIA = Profile(
    source="lv-ur", job="ingest-lv", store="lv-ur", filename="lv-ur-register", extension=".csv",
    file_url=("https://data.gov.lv/dati/dataset/4de9697f-850b-45ec-8bba-61fa09ce932f/resource/"
              "25e80bf3-f107-4ab4-89ef-251b5b9374e9/download/register.csv"),
    guard_names=True, ra="RA000423", read=table(LV_COLUMNS, fallback_encoding="utf-8"), mapper=lv_record)

BATCH5 = (LATVIA,)
