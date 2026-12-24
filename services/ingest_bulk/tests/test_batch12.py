"""Batch 12, on trial: the ACNC's register of charities (Australia), New Zealand's Charities Register (OData) and GOV.UK's
organisations. Every input is synthetic, in the layouts the publishers document."""

import io
import json
from datetime import date

import pytest
from lc_core.directory_id import mint
from lc_core.licence import records
from lc_core.status import default
from lc_ingest.bulk_batch12 import (ACNC_PACKAGE, AU_CHARITIES, GOVUK_API, GOVUK_ORGS, NZ_CHARITIES, govuk_fetch,
                                    govuk_plan, nz_fetch, nz_plan)
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES
from ingest_bulk.job import find_for


def category(source, word):
    found, mapped = default().category(source, word)
    assert mapped, f"{source}: {word!r} is not in config/status.yaml"
    return found


def mapped(profile, rows):
    kept, why = [], []
    for row in rows:
        try:
            kept.append(profile.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


class Gateway:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def get_json(self, url):
        self.asked.append(url)
        return self.answers[url]


def test_profiles_are_registered_with_licence_records():
    for profile in (AU_CHARITIES, NZ_CHARITIES, GOVUK_ORGS):
        assert PROFILES[profile.source] is profile
    licences = records()
    assert licences["au-acnc"]["id"] == "CC-BY-3.0-AU" and licences["nz-charities"]["id"] == "CC-BY-3.0-NZ"
    assert licences["gb-govuk-orgs"]["id"] == "OGL-UK-3.0"
    assert all(licences[s]["class"] == "open-attribution" for s in ("au-acnc", "nz-charities", "gb-govuk-orgs"))


# ---- Australia: ACNC ----

ACNC_CSV = (
    "ABN,Charity_Legal_Name,Other_Organisation_Names,Address_Type,Address_Line_1,Address_Line_2,Address_Line_3,"
    "Town_City,State,Postcode,Country,Charity_Website,Registration_Date,Date_Organisation_Established,Charity_Size,"
    "Number_of_Responsible_Persons,PBI,HPC\n"
    "11 005 357 522,Example Community Care Ltd,Example Care|Care Example,Street,1 Private Road,,,Ballarat,VIC,3350,"
    "Australia,https://example.org.au,3/12/2012,1/07/1990,Large,7,Y,N\n"
    "22005357523,Smallville Hall Committee,,Street,12 Home Street,,,Smallville,QLD,4000,Australia,,3/12/2012,,Small,"
    "3,N,N\n"
    "123,No Number Charity,,,,,,,,,,,,,,,,\n")


def test_acnc_reads_town_state_and_postcode_only_and_mints_under_its_own_register():
    rows = list(AU_CHARITIES.read(io.BytesIO(ACNC_CSV.encode())))
    assert all("Address_Line_1" not in r and "line1" not in r for r in rows)
    kept, why = mapped(AU_CHARITIES, rows)
    assert why == ["no ABN or name"]
    big, small = kept
    assert big["directoryId"] == mint("AU", "AU-ACNC", "11005357522") != mint("AU", "AU-ABN", "11005357522")
    assert big["registrationNumber"] == "11005357522" and big["registrationAuthority"] == "AU-ACNC"
    assert big["otherNames"] == ["Care Example", "Example Care"]
    assert big["legalForm"] == "Public benevolent institution" and small["legalForm"] == "Registered charity"
    assert big["incorporationDate"] == "1990-07-01" and "incorporationDate" not in small
    assert big["legalAddress"] == {"city": "Ballarat", "region": "VIC", "postalCode": "3350", "country": "AU"}
    assert "Private Road" not in json.dumps(kept) and "Home Street" not in json.dumps(kept)
    assert big["labels"] == ["charity-size:large"] and big["website"] == "https://example.org.au"
    assert category("au-acnc", big["legalStatus"]) == "active"


def test_acnc_finds_the_csv_in_data_gov_au_catalogue():
    name, url = AU_CHARITIES.parts[0]
    gateway = Gateway({ACNC_PACKAGE: {"result": {"resources": [
        {"url": "https://data.gov.au/data/dataset/x/resource/y/download/datadotgov_main.xlsx"},
        {"url": "https://data.gov.au/data/dataset/x/resource/z/download/datadotgov_main.csv"}]}}})
    assert url(gateway).endswith("/z/download/datadotgov_main.csv")
    key, found, filename = find_for(AU_CHARITIES, date(2026, 12, 24), AU_CHARITIES.parts[0])(gateway)
    assert key == "2026-W52 register" and filename == "au-acnc-2026-W52-register.csv"


# ---- New Zealand: Charities Register ----

def nz_url(skip, top=1000):
    return ("https://www.odata.charities.govt.nz/Organisations?$format=json&$orderby=OrganisationId"
            f"&$top={top}&$skip={skip}")


NZ_ROWS = [
    {"__metadata": {"uri": "x"}, "OrganisationId": 1, "Name": "Bayfair Community Garden",
     "CharityRegistrationNumber": "CC35535", "WebSiteURL": "http://garden.example.nz",
     "DateRegistered": "/Date(1215302400000)/", "DeregistrationDate": None, "CharityEmailAddress": "a@b.nz",
     "Telephoneday": "07 555 1234", "StreetAddress_line1": "5 Home Road", "StreetAddress_city": "Tauranga",
     "StreetAddress_postcode": "3116"},
    {"OrganisationId": 2, "Name": "Old Trust", "CharityRegistrationNumber": "CC10001",
     "DeregistrationDate": "/Date(1420070400000)/", "PostalAddress_line1": "PO Box 1"},
]


def test_nz_fetch_keeps_only_the_named_fields_and_pages_until_empty(capsys):
    gateway = Gateway({nz_url(0): {"d": NZ_ROWS}, nz_url(2): {"d": []}})
    out = io.BytesIO()
    nz_fetch(gateway, "nz-charities:all", out)
    text = out.getvalue().decode()
    for secret in ("a@b.nz", "555 1234", "Home Road", "PO Box", "__metadata"):
        assert secret not in text
    event = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert event["count"] == 2 and event["parts"] == 2
    assert "CharityEmailAddress" in event["reason"] and "a@b.nz" not in event["reason"]
    kept, why = mapped(NZ_CHARITIES, NZ_CHARITIES.read(io.BytesIO(out.getvalue())))
    assert why == []
    garden, old = kept
    assert garden["directoryId"] == mint("NZ", "NZ-CHARITIES", "CC35535")
    assert garden["legalStatus"] == "Registered" and old["legalStatus"] == "Deregistered"
    assert category("nz-charities", "Registered") == "active" and category("nz-charities", "Deregistered") == "inactive"
    assert garden["legalAddress"] == {"city": "Tauranga", "postalCode": "3116", "country": "NZ"}
    assert garden["website"] == "http://garden.example.nz"


def test_nz_fetch_follows_the_next_link_of_odata_v2():
    following = nz_url(1000)
    gateway = Gateway({nz_url(0): {"d": {"results": NZ_ROWS[:1], "__next": following}},
                       following: {"d": {"results": NZ_ROWS[1:]}}})
    out = io.BytesIO()
    nz_fetch(gateway, "nz-charities:all", out)
    assert gateway.asked == [nz_url(0), following]
    assert len([line for line in out.getvalue().splitlines() if line.strip()]) == 2


def test_nz_fetch_refuses_a_page_without_organisations():
    with pytest.raises(ValueError, match="without a list"):
        nz_fetch(Gateway({nz_url(0): {"error": "x"}}), "nz-charities:all", io.BytesIO())


def test_nz_plan_is_weekly():
    assert nz_plan(None, {}, date(2026, 12, 24)) == ("2026-W52", "nz-charities:all")


# ---- United Kingdom: GOV.UK organisations ----

def org(title, code, kind="Executive agency", status="live", closed=None, closed_at=None, abbreviation=None):
    return {"id": f"https://www.gov.uk/api/organisations/{title.lower().replace(' ', '-')}", "title": title,
            "format": kind, "web_url": f"https://www.gov.uk/government/organisations/{title.lower()}",
            "analytics_identifier": code,
            "details": {"slug": title.lower(), "abbreviation": abbreviation, "govuk_status": status,
                        "govuk_closed_status": closed, "closed_at": closed_at},
            "parent_organisations": [{"id": "https://www.gov.uk/api/organisations/parent"}],
            "child_organisations": [], "superseding_organisations": []}


def test_govuk_fetch_follows_the_pages_and_maps_the_bodies(capsys):
    second = GOVUK_API + "?page=2"
    gateway = Gateway({
        GOVUK_API: {"results": [org("Companies House", "EA73", abbreviation="CH"),
                                org("Old Agency", "OT12", status="closed", closed="merged",
                                    closed_at="2016-07-14T00:00:00.000+01:00")],
                    "total": 4, "next_page_url": second},
        second: {"results": [org("A Unit", "OT99", kind="Sub organisation"), org("No Code", None)], "total": 4}})
    out = io.BytesIO()
    govuk_fetch(gateway, "govuk:all", out)
    assert gateway.asked == [GOVUK_API, second]
    event = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert event["count"] == 4 and event["parts"] == 2 and event["total"] == 4
    kept, why = mapped(GOVUK_ORGS, GOVUK_ORGS.read(io.BytesIO(out.getvalue())))
    assert why == ["sub-organisation (part of another body)", "no GOV.UK analytics identifier"]
    ch, old = kept
    assert ch["directoryId"] == mint("GB", "GB-GOVUK", "EA73") and ch["otherNames"] == ["CH"]
    assert ch["legalForm"] == "Executive agency" and ch["legalStatus"] == "live"
    assert old["legalStatus"] == "closed: merged" and old["dissolutionDate"] == "2016-07-14"
    assert category("gb-govuk-orgs", "live") == "active"
    assert category("gb-govuk-orgs", "closed: merged") == "merged"
    assert category("gb-govuk-orgs", "closed: left_gov") == "inactive"


def test_govuk_fetch_refuses_a_next_page_elsewhere():
    gateway = Gateway({GOVUK_API: {"results": [], "next_page_url": "https://example.com/x"}})
    with pytest.raises(ValueError, match="unexpected place"):
        govuk_fetch(gateway, "govuk:all", io.BytesIO())


def test_govuk_find_uses_the_weekly_plan_and_names_the_code_on_trial():
    key, url, filename = find_for(GOVUK_ORGS, date(2026, 12, 24), code="abc123")(None, {})
    assert (key, url, filename) == ("2026-W52 @abc123", "govuk:all", "gb-govuk-orgs-2026-W52.jsonl")
    assert govuk_plan(None, {}, date(2026, 12, 24))[0] == "2026-W52"
