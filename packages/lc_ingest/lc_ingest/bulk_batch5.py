"""Bulk registers approved by the owner on 2026-12-03, batch 5, on trial first (docs/source-trials.md).

As in batches 3 and 4, the columns are read by name, from what the publisher documents; the first trial run says what
the file really holds.

- Latvia (Uzņēmumu reģistrs, the Register of Enterprises; data.gov.lv dataset "uz", CC0-1.0, daily): every legal
  subject on the register with its type, legal address, name, registration number, registration date and the date
  it was removed. Owner-supplied since 2026-12-04 (data.gov.lv redirects scripted downloads away): read from the
  cleaned bundle in intake/lv-ur/. Individual merchants and enterprises (IK, IND) and farm, fishing and family
  holdings (ZEM, ZVJ, GIM) are people's businesses, and are never in the cleaned files; the mapper skips them too,
  with representatives (PRV). Only reviewed types are kept; the trial names any other.
- Texas (the Comptroller's "Active Franchise Taxpayers", data.texas.gov 9cir-efmm, public domain; the free route to
  Texas entities, as the Secretary of State's own bulk data is paid): one row per franchise taxpayer. Kept: an
  entity the Secretary of State registered (an SOS or certificate-of-authority file number, record types U and V)
  of a reviewed type, keyed by that file number (GLEIF's RA000637). Skipped before any field is mapped: rows with
  only a Comptroller-assigned number (type X), and sole owners, sole proprietorships, estates, individuals' and
  general partnerships, joint ventures and trusts, which may be people. The taxpayer number is never kept. Codes
  as the Comptroller's record layout ("Franchise Layout.docx", the dataset's attachment) defines them.
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import datetime, timezone

from lc_core.directory_id import mint

from .bulk import Profile, _clean, plain_csv
from .bulk_batch3 import _address
from .countries import country_code
from .gleif import Skip
from .owner_supplied import fetch_for, locate_for, snapshot_read, tidy

# ---- Latvia: Register of Enterprises (owner-supplied since 2026-12-04) ----
# data.gov.lv redirects scripted downloads to a login-type path while a browser gets the file: the owner downloads
# it by hand, data-downloads' tools/clean_lv.py cleans it (people's businesses never written), and this reads the
# bundle the copy workflow puts in intake/lv-ur/. Skipping people's types here too is a second guard.

LV_PEOPLE = {"IK", "IND", "ZEM", "ZVJ", "GIM", "PRV"}  # people's businesses, and representatives
LV_FORMS = {  # reviewed: legal persons (the register's own description is the legal form)
    "SIA", "BDR", "KB", "AS", "PAR", "SAB", "FIL", "NOD", "AKF", "VU", "PS", "PSV", "DRZ", "PAJ", "KS", "KAT", "ARB",
    "SKT", "LIG", "ARV", "KBU", "PP", "POR", "KSS", "UZN", "POL", "SOU", "ROI", "KBS", "PPA", "ARA", "BAZ", "SE",
    "PAP", "SAV", "EIG", "REL", "MIS", "KLO", "DIE", "RON",
}
LV_NUMBER = re.compile(r"\d{11}|\d{9}")  # 9 digits: registrations from before the current format


def lv_record(row: dict) -> dict:
    kind = _clean(row.get("type")).upper()
    if kind in LV_PEOPLE:
        raise Skip("a person's business (individual merchant, farm or fishing holding)")
    if kind not in LV_FORMS:
        raise Skip(f"entity type not reviewed: {kind or 'none'}")
    number, name = _clean(row.get("regcode")), _clean(row.get("name"))
    if not LV_NUMBER.fullmatch(number) or not name:
        raise Skip("no number or name")
    terminated = _clean(row.get("terminated"))[:10]
    address = _clean(row.get("address"))
    return {
        "directoryId": mint("LV", "RA000423", number),
        "legalName": name,
        "legalForm": _clean(row.get("type_text")) or None,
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
    source="lv-ur", job="ingest-lv", store="lv-ur", filename="lv-ur", extension=".tar.gz", file_url="",
    guard_names=True, ra="RA000423", read=snapshot_read("lv"), mapper=lv_record,
    locate=locate_for("lv-ur"), fetch=fetch_for(), tidy=tidy)


# ---- Texas: Comptroller of Public Accounts, Active Franchise Taxpayers ----

TX_TEXAS = {  # formed in Texas
    "CT": "Texas profit corporation", "CL": "Texas limited liability company", "CN": "Texas non-profit corporation",
    "CP": "Texas professional corporation", "AP": "Texas professional association", "AB": "Texas business association",
    "PL": "Texas limited partnership", "PX": "Texas LLP registration", "ST": "Texas joint stock company",
    "TH": "Texas real estate investment trust", "CR": "Texas insurance corporation", "CW": "Texas railroad corporation",
    "FB": "Financial institution - state savings bank (Texas)", "FD": "Financial institution - state savings & loan (Texas)",
    "FI": "Financial institution - state credit union (Texas)", "FS": "Financial institution - state bank (Texas)",
}
TX_FOREIGN = {  # formed elsewhere, registered to do business in Texas
    "CF": "Foreign profit corporation", "CI": "Foreign limited liability company", "CM": "Foreign non-profit corporation",
    "CU": "Foreign professional corporation", "AF": "Foreign professional association", "AC": "Foreign business association",
    "CS": "Foreign insurance corporation", "CX": "Foreign railroad corporation", "PF": "Foreign limited partnership",
    "PY": "Foreign LLP registration", "SF": "Foreign joint stock company", "TF": "Foreign business trust",
    "TI": "Foreign real estate investment trust", "HF": "Foreign holding company",
}
TX_OTHER = {"AR": "Other association"}
TX_PEOPLE = {"IS", "S", "ES", "P", "PB", "PI", "PZ", "J", "PV", "PW", "TR"}  # sole owners, estates, partnerships, ...
TX_STATUS = {
    "A": "Active", "B": "Consolidated", "C": "Converted", "D": "Dissolved", "E": "Expired",
    "F": "Forfeited franchise tax", "G": "Miscellaneous", "I": "Closed by FDIC", "J": "State charter pulled",
    "K": "Forfeited registered agent", "L": "Forfeited registered office", "M": "Merger", "N": "Forfeited hot check",
    "P": "Forfeited court order", "R": "Reinstated", "T": "Terminated", "W": "Withdrawn",
    "Y": "Dead at conversion 69", "Z": "Dead at conversion 83",
}
TX_SELECT = {
    "taxpayer_name": "name", "taxpayer_address": "address", "taxpayer_city": "city", "taxpayer_state": "state",
    "taxpayer_zip": "zip", "taxpayer_organizational_type": "kind", "record_type_code": "record_type",
    "secretary_of_state_sos_or_coa_file_number": "file_number", "sos_charter_date": "charter_date",
    "sos_status_code": "status",
}
TX_URL = "https://data.texas.gov/resource/9cir-efmm.csv?" + urllib.parse.urlencode(
    {"$select": ",".join(f"{c} as {a}" for c, a in TX_SELECT.items()), "$order": ":id", "$limit": "20000000"},
    safe="$,()':")


def tx_record(row: dict) -> dict:
    kind = _clean(row.get("kind")).upper()
    if kind in TX_PEOPLE:
        raise Skip("may be a person (sole owner, estate, partnership, joint venture or trust)")
    record_type = _clean(row.get("record_type")).upper()
    if record_type not in ("U", "V"):
        raise Skip("no Secretary of State file number")
    form = TX_TEXAS.get(kind) or TX_FOREIGN.get(kind) or TX_OTHER.get(kind)
    if not form:
        raise Skip(f"entity type not reviewed: {kind or 'none'}")
    number, name = _clean(row.get("file_number")), _clean(row.get("name"))
    if not number or not name:
        raise Skip("no number or name")
    state, city = _clean(row.get("state")).upper(), _clean(row.get("city")).upper()
    address = _clean(row.get("address"))
    charter = _clean(row.get("charter_date"))[:10]
    if charter > datetime.now(timezone.utc).strftime("%Y-%m-%d"):
        charter = ""  # a charter date after today can't be right (210 in the first trial): left out, never guessed
    return {
        "directoryId": mint("US", "RA000637", number),
        "legalName": name,
        "legalForm": form,
        "legalJurisdiction": "US-TX" if kind in TX_TEXAS else None,
        "registrationAuthority": "US-TX-SOS",
        "registrationNumber": number,
        "legalStatus": TX_STATUS.get(_clean(row.get("status")).upper()),
        # A certificate of authority's date isn't the foreign entity's incorporation: kept for Texas entities only.
        "incorporationDate": (charter or None) if record_type == "U" else None,
        "legalAddress": _address(addressLines=[address] if address else [], city=city, region=state,
                                 postalCode=_clean(row.get("zip")),
                                 country="US" if len(state) == 2 else (country_code(state) or ""))
        if address or city else None,
        "recordMode": "mirror",
    }


TEXAS = Profile(
    source="us-tx-franchise", job="ingest-tx", store="us-tx", filename="us-tx-franchise-taxpayers", extension=".csv",
    file_url=TX_URL, guard_names=True, ra="RA000637", read=plain_csv(columns=list(TX_SELECT.values())),
    mapper=tx_record)

BATCH5 = (LATVIA, TEXAS)
