"""New York and Singapore registers to directory records.

New York (data.ny.gov, "Active Corporations: Beginning 1800"): only the
columns below are ever requested. The process, chairman and registered-agent
names and addresses, and the location's name, are never downloaded. The
company's own street address (location_address_1 and _2) is kept with its
city, state and ZIP (owner decisions 2026-11-16 and 2026-11-20): it is the
entity's legalAddress, not a person's. A line sent in care of someone ("c/o",
"care of", "attn"), which can name a person, is dropped. Until 2026-11-20 only
city, state and ZIP were kept, because a small LLC's location can be a home;
the owner approved the street as the company's published address. The upgrade
changes most records once, so it went through the volume guard as a logged,
one-time mapping upgrade (config/sources.yaml volume_guard).

Singapore (data.gov.sg, "ACRA Information on Corporate Entities"): sole
proprietorships and partnerships are registered business names held by
people, not legal entities, so they are dropped (Article 3.4). Officer
counts and audit firms are not kept.

Both mint directory IDs with GLEIF's code for the register (RA000628 for
New York, RA000523 for ACRA), so a company with an LEI merges with its
GLEIF record.
"""

from __future__ import annotations

import csv
import io
import re

from lc_core.directory_id import mint

from .countries import jurisdiction_of
from .gleif import Skip

NY_GLEIF_REGISTRY, NY_REGISTRY = "RA000628", "US-NY-DOS"
NY_COLUMNS = ["dos_id", "current_entity_name", "initial_dos_filing_date", "county", "jurisdiction", "entity_type",
              "location_address_1", "location_address_2", "location_city", "location_state", "location_zip"]
# A line sent in care of someone can name a person: never kept.
CARE_OF = re.compile(r"c/o|\bcare of\b|\battn\b|\battention\b", re.IGNORECASE)
SG_GLEIF_REGISTRY, SG_REGISTRY = "RA000523", "SG-ACRA"
SG_PEOPLE = {"Sole Proprietorship/ Partnership"}
SG_FORMER_NAMES = 15

US_STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "District of Columbia": "DC", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
    "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA",
    "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS", "Missouri": "MO", "Montana": "MT",
    "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM",
    "New York": "NY", "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK",
    "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD",
    "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
    "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY", "Puerto Rico": "PR",
}
US_CODES = set(US_STATES.values())


def _clean(value) -> str:
    return " ".join((value or "").split())


def street_lines(*values) -> list:
    """The street lines that are there, without any line sent in care of someone."""
    return [line for line in (_clean(v) for v in values) if line and not CARE_OF.search(line)]


def ny_record(row: dict) -> dict:
    number, name = _clean(row.get("dos_id")), _clean(row.get("current_entity_name"))
    if not number or not name:
        raise Skip("no number or name")
    state = _clean(row.get("location_state")).upper()
    address = {"addressLines": street_lines(row.get("location_address_1"), row.get("location_address_2")),
               "city": _clean(row.get("location_city")).upper(), "region": state,
               "postalCode": _clean(row.get("location_zip")), "country": "US" if state in US_CODES else ""}
    jurisdiction = US_STATES.get(_clean(row.get("jurisdiction")))
    abroad = None if jurisdiction else jurisdiction_of(row.get("jurisdiction"))  # 'CANADA', 'Cayman Islands'
    record = {
        "directoryId": mint("US", NY_GLEIF_REGISTRY, number),
        "legalName": name,
        "legalForm": _clean(row.get("entity_type")),
        "legalJurisdiction": f"US-{jurisdiction}" if jurisdiction else abroad,
        "registrationAuthority": NY_REGISTRY,
        "registrationNumber": number,
        "legalStatus": "Active",  # the dataset lists active corporations only
        "incorporationDate": _clean(row.get("initial_dos_filing_date"))[:10] or None,
        "legalAddress": {k: v for k, v in address.items() if v},
        "recordMode": "mirror",
    }
    return {k: v for k, v in record.items() if v not in (None, "", [], {})}


def sg_record(row: dict) -> dict:
    if _clean(row.get("entity_type_description")) in SG_PEOPLE:
        raise Skip("natural person")
    number, name = _clean(row.get("uen")).upper(), _clean(row.get("entity_name"))
    if not number or not name or number == "UEN":
        raise Skip("no number or name")
    unit = "-".join(p for p in (_clean(row.get("level_no")), _clean(row.get("unit_no"))) if p and p != "na")
    first = " ".join(p for p in (_clean(row.get("block")), _clean(row.get("street_name"))) if p and p.lower() != "na")
    lines = [first, f"#{unit}" if unit else "", _clean(row.get("building_name")),
             _clean(row.get("other_address_line1")), _clean(row.get("other_address_line2"))]
    address = {"addressLines": [line for line in lines if line and line.lower() != "na"],
               "postalCode": _clean(row.get("postal_code")), "country": "SG"}
    codes = [_clean(row.get("primary_ssic_code")), _clean(row.get("secondary_ssic_code"))]
    record = {
        "directoryId": mint("SG", SG_GLEIF_REGISTRY, number),
        "legalName": name,
        "otherNames": [n for n in (_clean(row.get(f"former_entity_name{i}")) for i in range(1, SG_FORMER_NAMES + 1))
                       if n and n.lower() != "na"],
        "legalForm": _clean(row.get("company_type_description")) or _clean(row.get("entity_type_description")),
        "legalJurisdiction": "SG" if "Foreign" not in _clean(row.get("entity_type_description")) else None,
        "registrationAuthority": SG_REGISTRY,
        "registrationNumber": number,
        "legalStatus": _clean(row.get("entity_status_description")),
        "incorporationDate": _clean(row.get("registration_incorporation_date"))[:10] or None,
        "legalAddress": {k: v for k, v in address.items() if v},
        "industryCodes": [c for c in codes if c and c.lower() != "na"],
        "recordMode": "mirror",
    }
    return {k: v for k, v in record.items() if v not in (None, "", [], {}, "na")}


def read_csv(binary_file):
    """Rows of one CSV, or several CSVs joined end to end (repeated header rows are skipped)."""
    reader = csv.reader(io.TextIOWrapper(binary_file, encoding="utf-8", newline=""))
    header = None
    for row in reader:
        if header is None:
            header = [h.strip() for h in row]
            continue
        if [c.strip() for c in row] == header:
            continue
        yield dict(zip(header, row))
