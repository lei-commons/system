"""Batch 12 (sources the owner approved on 2026-11-22, built 2026-12-24), on trial first (docs/source-trials.md).

Their layouts were read in the publishers' documentation, never in a downloaded file (the session never downloads).
What the documentation didn't confirm is an assumption the first trial run checks: a missing column or field stops the
run with the names the file or API has, never a value.

- Australia (the ACNC's register of charities, data.gov.au, CC BY 3.0 AU): the weekly CSV (``datadotgov_main.csv``),
  found through data.gov.au's catalogue. Every charity has an ABN, so nearly all are already in the directory through
  the ABN extract (au-abr-abn) or ASIC (au-asic); the trial measures what the register adds (charity status, size,
  establishment date). Minted under AU-ACNC with the ABN as the number: never merged by guess with the ABN record,
  so promotion needs a decision on linking the two (they share the ABN, an exact key). Of the address only the town,
  state and postcode are read: a small charity's address can be a responsible person's home. Responsible persons are
  not in the file.
- New Zealand (Charities Services' register of charities, its keyless OData service, CC BY 3.0 NZ): the Organisations
  set as JSON, in pages ordered by OrganisationId. Only the fields named in ``NZ_FIELDS`` are kept as each page is
  read: the charity's email, telephone, fax, postal and street address lines and every officer are never written. A
  charity's registration date is the date it registered with Charities Services, not its founding, so it isn't an
  incorporation date. Minted under NZ-CHARITIES with the registration number (CC12345).
- United Kingdom (GOV.UK's organisations API, OGL v3): every central government organisation on GOV.UK
  (departments, agencies, public bodies, courts and tribunals, devolved administrations), about 1,200, in pages of 20.
  A sub-organisation (part of another body) is skipped. Minted under GB-GOVUK with the organisation's GOV.UK analytics
  identifier (D6, EA73, ...), which stays when the body is renamed (its web address doesn't); a body without one is
  skipped. Parent and child links are kept in the trial's file for a later relationships step, not mapped yet.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone

from lc_core.directory_id import mint
from lc_core.fetch import FetchError

from .bulk import Profile, _clean, ckan_resource
from .bulk_batch3 import Columns, _address, table
from .bulk_batch10 import _event, _settings
from .gleif import Skip


def _date(value) -> str | None:
    """'/Date(1325376000000)/' (OData's JSON), '2012-01-01T00:00:00', '1/02/2012' (day first) or '2012-01-02' as an ISO
    date; anything else None."""
    text = _clean(value)
    m = re.fullmatch(r"/Date\((-?\d+)(?:[+-]\d{4})?\)/", text)
    if m:
        return datetime.fromtimestamp(int(m[1]) / 1000, timezone.utc).date().isoformat()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:\s.*)?", text)
    if m:
        text = f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}"
    try:
        return date.fromisoformat(text[:10]).isoformat() if text else None
    except ValueError:
        return None


def _week(today: date) -> str:
    year, week, _ = today.isocalendar()
    return f"{year}-W{week:02d}"


# ---- Australia: the ACNC register of charities ----

ACNC_PACKAGE = "https://data.gov.au/data/api/3/action/package_show?id=acnc-register"
ACNC_FILE = "datadotgov_main.csv"
ACNC_COLUMNS = Columns(
    {"abn": ("ABN",), "name": ("Charity_Legal_Name", "Charity Legal Name")},
    {"other": ("Other_Organisation_Names", "Other Organisation Names"),
     "city": ("Town_City", "Town/City", "Town City"), "state": ("State",), "postcode": ("Postcode",),
     "country": ("Country",), "website": ("Charity_Website", "Charity Website"),
     "registered": ("Registration_Date", "Registration Date"),
     "established": ("Date_Organisation_Established", "Date Organisation Established"),
     "size": ("Charity_Size", "Charity Size"), "pbi": ("PBI",), "hpc": ("HPC",)})
ACNC_STATUS = "Registered charity"  # the dataset lists the charities on the register (data.gov.au's notes)
ACNC_STATES = {"ACT", "NSW", "NT", "QLD", "SA", "TAS", "VIC", "WA"}


def acnc_url(gateway) -> str:
    return ckan_resource(gateway, ACNC_PACKAGE, lambda rs: next(
        (r for r in rs if (r.get("url") or "").lower().endswith(ACNC_FILE)), None), "data.gov.au")["url"]


def _yes(value) -> bool:
    return _clean(value).lower() in ("y", "yes", "true", "1")


def acnc_record(row: dict) -> dict:
    abn, name = re.sub(r"\D", "", _clean(row.get("abn"))), _clean(row.get("name"))
    if len(abn) != 11 or not name:
        raise Skip("no ABN or name")
    others = [n for n in (_clean(x) for x in re.split(r"[|;]", _clean(row.get("other")))) if n and n != name]
    state, postcode = _clean(row.get("state")).upper(), _clean(row.get("postcode"))
    country = _clean(row.get("country")).upper()
    size = _clean(row.get("size"))
    kinds = [label for label, flag in (("Public benevolent institution", "pbi"), ("Health promotion charity", "hpc"))
             if _yes(row.get(flag))]
    return {
        "directoryId": mint("AU", "AU-ACNC", abn),
        "legalName": name,
        "otherNames": sorted(set(others)),
        "legalForm": kinds[0] if kinds else "Registered charity",
        "legalJurisdiction": "AU",
        "registrationAuthority": "AU-ACNC",
        "registrationNumber": abn,
        "legalStatus": ACNC_STATUS,
        "incorporationDate": _date(row.get("established")),
        "legalAddress": _address(city=_clean(row.get("city")), region=state if state in ACNC_STATES else "",
                                 postalCode=postcode if postcode.isdigit() else "",
                                 country="AU" if country in ("", "AU", "AUSTRALIA") else "")
        if row.get("city") or state else None,
        "website": _clean(row.get("website")) or None,
        "labels": [f"charity-size:{size.lower()}"] if size else [],
        "recordMode": "mirror",
    }


AU_CHARITIES = Profile(
    source="au-acnc", job="ingest-au-acnc", store="au-acnc", filename="au-acnc", extension=".csv", file_url="",
    guard_names=True, ra="AU-ACNC", read=table(ACNC_COLUMNS), mapper=acnc_record, parts=(("register", acnc_url),))


# ---- New Zealand: the Charities Register (OData) ----

NZ_API = ("https://www.odata.charities.govt.nz/Organisations?$format=json&$orderby=OrganisationId"
          "&$top={top}&$skip={skip}")
NZ_DEFAULTS = {"page_size": 1000, "max_pages": 400}
# Kept as each page is read; every other field (email, telephone, fax, postal and street address lines, officers'
# links) is never written. Matched without regard to case or underscores.
NZ_FIELDS = {"organisationid", "name", "charityregistrationnumber", "websiteurl", "dateregistered",
             "deregistrationdate", "deregistrationreasons", "registrationstatus", "organisationaltype",
             "streetaddresscity", "streetaddresspostcode", "streetaddresscountry"}
NZ_NUMBER = re.compile(r"[A-Z]{2}\d{3,6}")


def _nz_key(name: str) -> str:
    return re.sub(r"[_\s]", "", name).lower()


def _nz_page(answer) -> tuple[list, str | None]:
    """A page's rows and its next link, from OData v2 ({"d": [...]} or {"d": {"results": [...], "__next": ...}}) or
    v4 ({"value": [...], "@odata.nextLink": ...})."""
    if isinstance(answer, dict) and "d" in answer:
        d = answer["d"]
        if isinstance(d, list):
            return d, None
        if isinstance(d, dict) and isinstance(d.get("results"), list):
            return d["results"], d.get("__next")
    if isinstance(answer, dict) and isinstance(answer.get("value"), list):
        return answer["value"], answer.get("@odata.nextLink") or answer.get("odata.nextLink")
    raise ValueError(f"the Charities OData service answered without a list of organisations "
                     f"(keys {sorted(answer)[:10] if isinstance(answer, dict) else type(answer).__name__})")


def nz_plan(gateway, manifest: dict, today: date):
    """The whole register once a week (its own weekly key)."""
    return _week(today), "nz-charities:all"


def nz_fetch(gateway, url: str, out) -> int:
    """Every organisation, page after page (the next link when the service gives one, else $skip), one JSON line each
    with only ``NZ_FIELDS``."""
    cfg = {**NZ_DEFAULTS, **_settings("nz-charities")}
    top = int(cfg["page_size"])
    out.write(b"\n")  # never an empty file (the run's file check refuses one)
    written, pages, rows, skip, dropped, paged_by_links = 1, 0, 0, 0, set(), False
    target = NZ_API.format(top=top, skip=0)
    while target:
        if pages >= int(cfg["max_pages"]):
            raise FetchError(f"Charities OData: more than {cfg['max_pages']} pages in one run")
        if not target.startswith("https://www.odata.charities.govt.nz/"):
            raise ValueError(f"the next page is served from an unexpected place: {target[:120]}")
        found, following = _nz_page(gateway.get_json(target))
        pages += 1
        for row in found:
            if not isinstance(row, dict):
                continue
            kept = {k: v for k, v in row.items() if _nz_key(k) in NZ_FIELDS}
            dropped.update(k for k in row if _nz_key(k) not in NZ_FIELDS and k != "__metadata")
            line = (json.dumps(kept, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            out.write(line)
            written += len(line)
            rows += 1
        skip += len(found)
        # a service that pages by next links ends with a page without one; otherwise ask on until an empty page
        paged_by_links = paged_by_links or bool(following)
        target = following or (None if paged_by_links or not found else NZ_API.format(top=top, skip=skip))
    # field names only (never values): what the service offers beyond what is kept
    _event({"event": "nz-read", "source": "nz-charities", "count": rows, "parts": pages,
            "reason": "fields not kept: " + ", ".join(sorted(dropped))[:1500]})
    return written


def nz_read(binary_file):
    for line in binary_file:
        if line.strip():
            yield {_nz_key(k): v for k, v in json.loads(line).items()}


def nz_record(row: dict) -> dict:
    number, name = _clean(row.get("charityregistrationnumber")).upper(), _clean(row.get("name"))
    if not NZ_NUMBER.fullmatch(number) or not name:
        raise Skip("no registration number or name")
    status = _clean(row.get("registrationstatus"))
    gone = _date(row.get("deregistrationdate"))
    if not status:
        status = "Deregistered" if gone else "Registered"
    kind = _clean(row.get("organisationaltype"))
    city, postcode = _clean(row.get("streetaddresscity")), _clean(row.get("streetaddresspostcode"))
    country = _clean(row.get("streetaddresscountry")).upper()
    return {
        "directoryId": mint("NZ", "NZ-CHARITIES", number),
        "legalName": name,
        "legalForm": kind if kind and not kind.isdigit() else "Registered charity",
        "legalJurisdiction": "NZ",
        "registrationAuthority": "NZ-CHARITIES",
        "registrationNumber": number,
        "legalStatus": status,
        "dissolutionDate": None,  # deregistered as a charity, not necessarily dissolved
        "legalAddress": _address(city=city, postalCode=postcode if postcode.isdigit() else "",
                                 country="NZ" if country in ("", "NZ", "NEW ZEALAND") else "")
        if city else None,
        "website": _clean(row.get("websiteurl")) or None,
        "recordMode": "mirror",
    }


NZ_CHARITIES = Profile(
    source="nz-charities", job="ingest-nz-charities", store="nz-charities", filename="nz-charities",
    extension=".jsonl", file_url="", guard_names=True, ra="NZ-CHARITIES", read=nz_read, mapper=nz_record,
    plan=nz_plan, fetch=nz_fetch)


# ---- United Kingdom: GOV.UK organisations ----

GOVUK_API = "https://www.gov.uk/api/organisations"
GOVUK_DEFAULTS = {"max_pages": 200}
GOVUK_SKIP = {"Sub organisation", "Sub-organisation"}  # part of another body, not a body of its own


def govuk_plan(gateway, manifest: dict, today: date):
    """The whole list once a week (its own weekly key)."""
    return _week(today), "govuk:all"


def _govuk_next(page: dict) -> str | None:
    following = page.get("next_page_url")
    if not following:
        links = (page.get("_response_info") or {}).get("links") or []
        following = next((link.get("href") for link in links if isinstance(link, dict) and link.get("rel") == "next"),
                         None)
    return following or None


def _govuk_links(items) -> list:
    return [_clean(i.get("id")) for i in items or [] if isinstance(i, dict) and _clean(i.get("id"))]


def govuk_fetch(gateway, url: str, out) -> int:
    """Every organisation, page after page (``next_page_url``), one JSON line each with the fields the mapper reads and
    the parent and child links."""
    cfg = {**GOVUK_DEFAULTS, **_settings("gb-govuk-orgs")}
    out.write(b"\n")
    written, pages, rows, total = 1, 0, 0, None
    target = GOVUK_API
    while target:
        if pages >= int(cfg["max_pages"]):
            raise FetchError(f"GOV.UK organisations: more than {cfg['max_pages']} pages in one run")
        if not target.startswith(GOVUK_API):
            raise ValueError(f"the next page is served from an unexpected place: {target[:120]}")
        page = gateway.get_json(target)
        pages += 1
        if not isinstance(page, dict) or not isinstance(page.get("results"), list):
            raise ValueError("a GOV.UK organisations page holds no list of results")
        total = page.get("total", total)
        for org in page["results"]:
            if not isinstance(org, dict):
                continue
            details = org.get("details") or {}
            kept = {"id": org.get("id"), "title": org.get("title"), "format": org.get("format"),
                    "web_url": org.get("web_url"), "analytics_identifier": org.get("analytics_identifier"),
                    "abbreviation": details.get("abbreviation"), "slug": details.get("slug"),
                    "govuk_status": details.get("govuk_status"),
                    "govuk_closed_status": details.get("govuk_closed_status"), "closed_at": details.get("closed_at"),
                    "parents": _govuk_links(org.get("parent_organisations")),
                    "children": _govuk_links(org.get("child_organisations")),
                    "superseding": _govuk_links(org.get("superseding_organisations"))}
            line = (json.dumps(kept, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            out.write(line)
            written += len(line)
            rows += 1
        target = _govuk_next(page)
    _event({"event": "govuk-read", "source": "gb-govuk-orgs", "count": rows, "parts": pages, "total": total})
    return written


def govuk_read(binary_file):
    for line in binary_file:
        if line.strip():
            yield json.loads(line)


def _govuk_status(org: dict) -> str | None:
    status, closed = _clean(org.get("govuk_status")).lower(), _clean(org.get("govuk_closed_status")).lower()
    if status == "closed":
        return f"closed: {closed}" if closed else "closed"
    return status or None


def govuk_record(org: dict) -> dict:
    code, name, kind = _clean(org.get("analytics_identifier")), _clean(org.get("title")), _clean(org.get("format"))
    if not name:
        raise Skip("no name")
    if kind in GOVUK_SKIP:
        raise Skip("sub-organisation (part of another body)")
    if not re.fullmatch(r"[A-Z]{1,4}\d{1,5}", code):
        raise Skip("no GOV.UK analytics identifier")
    abbreviation = _clean(org.get("abbreviation"))
    closed = _date(org.get("closed_at"))
    status = _govuk_status(org)
    return {
        "directoryId": mint("GB", "GB-GOVUK", code),
        "legalName": name,
        "otherNames": [abbreviation] if abbreviation and abbreviation != name else [],
        "legalForm": kind or None,
        "legalJurisdiction": "GB",
        "registrationAuthority": "GB-GOVUK",
        "registrationNumber": code,
        "legalStatus": status,
        "dissolutionDate": closed if status and status.startswith("closed") else None,
        "website": _clean(org.get("web_url")) or None,
        "recordMode": "mirror",
    }


GOVUK_ORGS = Profile(
    source="gb-govuk-orgs", job="ingest-gb-govuk", store="gb-govuk-orgs", filename="gb-govuk-orgs", extension=".jsonl",
    file_url="", guard_names=True, ra="GB-GOVUK", read=govuk_read, mapper=govuk_record, plan=govuk_plan,
    fetch=govuk_fetch)

BATCH12 = (AU_CHARITIES, NZ_CHARITIES, GOVUK_ORGS)
