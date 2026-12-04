"""Pennsylvania's registered businesses (data.pa.gov xvd7-5r2c), on trial: the export never asks for an officer's
name or role, and the job groups the officers' rows into one row per business. The file is synthetic, in the
layout the export returns."""

import io
import urllib.parse

from lc_core.directory_id import mint
from lc_ingest.bulk_batch4 import PA_FIELDS, PA_URL, PENNSYLVANIA
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES

PHILLY = ("1 MARKET ST", "", "Philadelphia", "PA", "19103")


def line(number, name, kind, created="", address=PHILLY):
    return ",".join(f'"{v}"' for v in [number, name, kind, created, *address])


def mapped(*lines):
    data = ("\n".join([",".join(f'"{c}"' for c in PA_FIELDS), *lines]) + "\n").encode("utf-8")
    kept, why = [], []
    for row in PENNSYLVANIA.read(io.BytesIO(data)):
        try:
            kept.append(PENNSYLVANIA.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


def test_the_export_asks_only_for_the_business_s_fields():
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(PA_URL).query)
    assert urllib.parse.urlsplit(PA_URL).hostname == "data.pa.gov"
    assert "$group" not in query
    select = query["$select"][0]
    for officer in ("first_name", "middle_name", "last_name", "party_type"):
        assert officer not in select
    assert PROFILES["us-pa-dos"] is PENNSYLVANIA


def test_the_officers_rows_become_one_record_per_business():
    kept, why = mapped(
        line("0001234", "Keystone Widgets LLC", "Domestic Limited Liability Company", "2001-05-03T00:00:00.000"),
        line("0001234", "Keystone Widgets LLC", "Domestic Limited Liability Company", "2001-05-03T00:00:00.000"),
        line("0001234", "Keystone Widgets LLC", "Domestic Limited Liability Company", "2001-05-03T00:00:00.000"))
    assert why == []
    (r,) = kept
    assert r["directoryId"] == mint("US", "RA000632", "0001234") and r["registrationNumber"] == "0001234"
    assert r["legalJurisdiction"] == "US-PA" and r["registrationAuthority"] == "US-PA-DOS"
    assert r["legalForm"] == "Domestic Limited Liability Company" and r["legalStatus"] == "Active"
    assert r["incorporationDate"] == "2001-05-03"
    assert r["legalAddress"] == {"addressLines": ["1 MARKET ST"], "city": "PHILADELPHIA", "region": "PA",
                                 "postalCode": "19103", "country": "US"}


def test_an_address_the_rows_disagree_on_is_left_out_and_the_placeholder_date_too():
    other = ("22 OAK LN", "", "Pittsburgh", "PA", "15201")
    kept, _ = mapped(line("7", "Allegheny Holdings Inc", "Foreign Business Corporation", "1753-01-01T00:00:00.000"),
                     line("7", "Allegheny Holdings Inc", "Foreign Business Corporation", "1753-01-01T00:00:00.000", other))
    (r,) = kept
    assert "legalAddress" not in r and "incorporationDate" not in r
    assert "legalJurisdiction" not in r  # a foreign corporation: formed elsewhere, the dataset doesn't say where


def test_unreviewed_types_and_rows_without_a_number_or_name_are_skipped():
    _, why = mapped(line("9", "Something", "Domestic Business Trust"),
                    line("", "No Number Corp", "Domestic Business Corporation"))
    assert sorted(why) == ["entity type not reviewed: Domestic Business Trust", "no number or name"]
