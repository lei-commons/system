"""Batch 11 (2026-12-23), on trial: Statistics Canada's Open Database of Businesses (ca-statcan-odbus).

- Canada (ODBus, version 1, released 2023-11-28; Open Government Licence - Canada): about 446,000 businesses from 35
  municipal and provincial business-licence lists, mostly in Ontario, British Columbia and Alberta. StatCan's site
  refuses scripted access, so the owner downloads it by hand; data-downloads' tools/clean_odbus.py keeps only names
  with a legal-form marker (legal persons; never a sole proprietor's own name), no home-based business or home
  rental, and one record per name and province (a business with several licences is listed once). It is not a
  register: there is no registration number, so a record is minted under a lei-commons scheme (CA-ODBUS) with the
  file's record ID, stable within this frozen release. A licence's status (Active, Pending, Not Active) isn't the
  entity's legal status: config/status.yaml maps it conservatively. Every record says which list it came from and
  when (``provider:``, ``as-of:`` labels). Coordinates, employee counts, business and licence numbers are never read.
"""

from __future__ import annotations

from lc_core.directory_id import mint

from .bulk import Profile, _clean
from .bulk_batch3 import _address
from .bulk_batch9 import _snapshot
from .gleif import Skip
from .owner_supplied import fetch_for, locate_for, tidy

ODBUS_COLUMNS = ("idx", "name", "alt_name", "province", "city", "address", "postal_code", "status", "naics", "provider")
ODBUS_RELEASE = "2023-11"  # version 1, released 2023-11-28
ODBUS_PROVINCES = {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}


def odbus_read(binary_file):
    yield from _snapshot("odbus", ODBUS_COLUMNS, "the ODBus bundle")(binary_file)


def odbus_record(row: dict) -> dict:
    idx, name = _clean(row.get("idx")), _clean(row.get("name"))
    if len(idx) != 20 or not name:
        raise Skip("no record ID or name")
    province = _clean(row.get("province")).upper()
    province = province if province in ODBUS_PROVINCES else ""
    alt = _clean(row.get("alt_name"))
    naics = _clean(row.get("naics"))
    address, city, postcode = _clean(row.get("address")), _clean(row.get("city")), _clean(row.get("postal_code"))
    provider = _clean(row.get("provider"))
    return {
        "directoryId": mint("CA", "CA-ODBUS", idx),
        "legalName": name,
        "otherNames": [alt] if alt and alt.upper() != name.upper() else [],
        "legalJurisdiction": f"CA-{province}" if province else "CA",
        # Not a register: a lei-commons scheme for the ODBus record ID (no registration number in the file).
        "registrationAuthority": "CA-ODBUS",
        "registrationNumber": idx,
        "legalStatus": _clean(row.get("status")) or None,
        "industryCodes": [naics] if naics.isdigit() else [],
        "legalAddress": _address(addressLines=[address] if address else [], city=city, region=province,
                                 postalCode=postcode, country="CA"),
        "labels": [f"as-of:{ODBUS_RELEASE}"] + ([f"provider:{provider}"] if provider else []),
        "recordMode": "mirror",
    }


ODBUS = Profile(
    source="ca-statcan-odbus", job="ingest-ca-odbus", store="ca-statcan-odbus", filename="ca-statcan-odbus",
    extension=".tar.gz", file_url="", guard_names=True, ra="CA-ODBUS", read=odbus_read, mapper=odbus_record,
    locate=locate_for("ca-statcan-odbus"), fetch=fetch_for(), tidy=tidy)


BATCH11 = (ODBUS,)
