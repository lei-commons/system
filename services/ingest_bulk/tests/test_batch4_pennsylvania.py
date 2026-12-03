"""Pennsylvania's registered businesses (data.pa.gov xvd7-5r2c), on trial: the grouped query never asks for an
officer's name or role, and the file is synthetic, in the layout the query returns."""

import io
import urllib.parse

from lc_core.directory_id import mint
from lc_ingest.bulk_batch4 import PA_COLUMNS, PA_URL, PENNSYLVANIA
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES

HEAD = ",".join(f'"{c}"' for c in PA_COLUMNS)


def row(number, name, kind, created="", lo=("1 MARKET ST", "", "Philadelphia", "PA", "19103"), hi=None):
    hi = hi or lo
    values = [number, name, kind, created] + [v for pair in zip(lo, hi) for v in pair]
    return ",".join(f'"{v}"' for v in values)


def read(*rows):
    data = "\n".join((HEAD,) + rows) + "\n"
    return list(PENNSYLVANIA.read(io.BytesIO(data.encode("utf-8"))))


def mapped(rows):
    kept, why = [], []
    for r in rows:
        try:
            kept.append(PENNSYLVANIA.record(r))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


def test_the_query_asks_only_for_the_business_s_fields_one_row_per_business():
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(PA_URL).query)
    assert urllib.parse.urlsplit(PA_URL).hostname == "data.pa.gov"
    assert query["$group"] == ["filing_number"]
    select = query["$select"][0]
    for officer in ("first_name", "middle_name", "last_name", "party_type"):
        assert officer not in select
    assert PROFILES["us-pa-dos"] is PENNSYLVANIA


def test_a_business_maps_to_a_record():
    kept, why = mapped(read(row("0001234", "Keystone Widgets LLC", "Domestic Limited Liability Company",
                                "2001-05-03T00:00:00.000")))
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
    kept, _ = mapped(read(row("7", "Allegheny Holdings Inc", "Foreign Business Corporation", "1753-01-01T00:00:00.000",
                              hi=other)))
    (r,) = kept
    assert "legalAddress" not in r and "incorporationDate" not in r
    assert "legalJurisdiction" not in r  # a foreign corporation: formed elsewhere, the dataset doesn't say where


def test_unreviewed_types_and_rows_without_a_number_or_name_are_skipped():
    _, why = mapped(read(row("9", "Something", "Domestic Business Trust"), row("", "No Number Corp",
                                                                              "Domestic Business Corporation")))
    assert why == ["entity type not reviewed: Domestic Business Trust", "no number or name"]
