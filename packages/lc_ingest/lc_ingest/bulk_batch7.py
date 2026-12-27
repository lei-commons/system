"""Owner-supplied registers added 2026-12-16, on trial first (docs/source-trials.md).

Both are downloaded by the owner by hand, cleaned by data-downloads' tools (people's businesses and every person
column never written), and read here from the bundle the copy workflow puts in intake/<source>/.

- Iowa (the Secretary of State's "Active Iowa Business Entities", data.iowa.gov ez5t-3qay, CC BY 4.0): every active
  entity with its corporation type, effective date and home office. The portal asks scripted clients to sign in.
  General partnerships are left out (their partners may be people). No GLEIF code is used for the register yet, so
  the directory ID is minted under US-IA-SOS.
- Basel-Landschaft, Switzerland (data.bl.ch 12480, the Federal Commercial Registry Office's daily Zefix extract of the
  canton's legal units; free use, source named): UID, name, legal form, status and seat address. Sole
  proprietorships, general and limited partnerships and heads of family communities are left out (may be people).
  Keyed by the UID (CHE-123.456.789), minted under CH-UID. One canton of 26: the rest of Switzerland needs Zefix's
  own data.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from lc_core.directory_id import mint

from .bulk import Profile, _clean
from .bulk_batch3 import _address
from .countries import alpha3_code, country_code
from .gleif import Skip
from .registers import US_CODES
from .owner_supplied import fetch_for, locate_for, snapshot_read, tidy


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ---- Iowa: Secretary of State, active business entities (owner-supplied) ----

IA_PEOPLE = {"43", "46"}  # general partnerships, county general partnerships: their partners may be people
IA_NUMBER = re.compile(r"\d{1,10}")
IA_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def ia_country(country: str, state: str) -> str:
    """The home office's country: an ISO alpha-3 code (the register's form), a two-letter code or an English name;
    with no country, a US state's code names the US. Anything else is left out, never guessed. (Before 2026-12-27
    only USA, CAN and GBR were read, so a foreign entity's home office elsewhere, or with the country left blank,
    lost its only place and the record was anomalous.)"""
    country, state = _clean(country).upper(), _clean(state).upper()
    if country:
        return alpha3_code(country) or country_code(country) or ""
    return "US" if state in US_CODES else ""


def ia_record(row: dict) -> dict:
    kind = _clean(row.get("type"))
    code, _, words = kind.partition(" - ")
    if code.strip() in IA_PEOPLE:
        raise Skip("a general partnership (partners may be people)")
    number, name = _clean(row.get("corp_number")), _clean(row.get("name"))
    if not IA_NUMBER.fullmatch(number) or not name:
        raise Skip("no number or name")
    words = words.strip() or kind
    foreign = "FOREIGN" in words.upper()
    effective = _clean(row.get("effective_date"))[:10]
    if not IA_DATE.fullmatch(effective) or not "1600-01-01" <= effective <= _today():
        effective = ""  # a date that can't be right is left out, never guessed
    state, country = _clean(row.get("state")).upper(), _clean(row.get("country")).upper()
    lines = [x for x in (_clean(row.get("address_1")), _clean(row.get("address_2"))) if x]
    city = _clean(row.get("city")).upper()
    iso = ia_country(country, state)
    return {
        "directoryId": mint("US", "US-IA-SOS", number),
        "legalName": name,
        "legalForm": words or None,
        "legalJurisdiction": None if foreign else "US-IA",
        "registrationAuthority": "US-IA-SOS",
        "registrationNumber": number,
        "legalStatus": "Active",  # the dataset lists active entities only
        # A foreign entity's effective date is its authority to do business in Iowa, not its incorporation.
        "incorporationDate": None if foreign else (effective or None),
        "legalAddress": _address(addressLines=lines, city=city, region=state if iso == "US" else "",
                                 postalCode=_clean(row.get("zip")), country=iso) if lines or city or iso else None,
        "recordMode": "mirror",
    }


IOWA = Profile(
    source="us-ia-sos", job="ingest-us-ia", store="us-ia-sos", filename="us-ia-sos", extension=".tar.gz",
    file_url="", guard_names=True, ra="US-IA-SOS", read=snapshot_read("ia"), mapper=ia_record,
    locate=locate_for("us-ia-sos"), fetch=fetch_for(), tidy=tidy)


# ---- Switzerland, Basel-Landschaft: the commercial register's legal units (Zefix extract, owner-supplied) ----

CH_PEOPLE = {"Einzelunternehmen", "Kollektivgesellschaft (KlG)", "Kommanditgesellschaft (KmG)",
             "Haupt von Gemeinderschaft"}
CH_UID = re.compile(r"CHE(\d{3})(\d{3})(\d{3})")


def chbl_record(row: dict) -> dict:
    form = _clean(row.get("form"))
    if form in CH_PEOPLE:
        raise Skip("a sole proprietorship, partnership or family community (may be people)")
    m = CH_UID.fullmatch(_clean(row.get("uid")).upper())
    name = _clean(row.get("name"))
    if not m or not name:
        raise Skip("no UID or name")
    uid = "CHE-{}.{}.{}".format(*m.groups())
    street = " ".join(x for x in (_clean(row.get("street")), _clean(row.get("house_number"))) if x)
    town = _clean(row.get("town")) or _clean(row.get("seat"))
    return {
        "directoryId": mint("CH", "CH-UID", uid),
        "legalName": name,
        "legalForm": form or None,
        "legalJurisdiction": "CH",
        "registrationAuthority": "CH-UID",
        "registrationNumber": uid,
        "legalStatus": _clean(row.get("status")).upper() or None,
        "legalAddress": _address(addressLines=[street] if street else [], city=town, region="CH-BL",
                                 postalCode=_clean(row.get("postcode")), country="CH"),
        "recordMode": "mirror",
    }


BASEL_LANDSCHAFT = Profile(
    source="ch-bl-zefix", job="ingest-ch-bl", store="ch-bl-zefix", filename="ch-bl-zefix", extension=".tar.gz",
    file_url="", guard_names=True, ra="CH-UID", read=snapshot_read("chbl"), mapper=chbl_record,
    locate=locate_for("ch-bl-zefix"), fetch=fetch_for(), tidy=tidy)

BATCH7 = (IOWA, BASEL_LANDSCHAFT)
