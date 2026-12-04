"""Texas's franchise taxpayers (data.texas.gov 9cir-efmm, public domain), on trial. The file is synthetic, in the
layout the query returns; codes as the Comptroller's record layout defines them."""

import io
import urllib.parse

from lc_core.directory_id import mint
from lc_ingest.bulk_batch5 import TEXAS, TX_SELECT, TX_URL
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES

HEAD = ",".join(TX_SELECT.values())
ROWS = [
    "LONE STAR WIDGETS LLC,100 CONGRESS AVE,AUSTIN,TX,78701,CL,U,0801234567,2015-04-01T00:00:00.000,A",
    "ACME HOLDINGS INC,1 MAIN ST,WILMINGTON,DE,19801,CF,V,0009876543,2001-02-03T00:00:00.000,F",
    "JOHN Q PUBLIC,5 ELM ST,DALLAS,TX,75201,IS,X,,,",
    "SMITH FAMILY TRUST,9 OAK RD,HOUSTON,TX,77001,TR,U,0807777777,2010-01-01T00:00:00.000,A",
    "SOMETHING LP,2 PINE ST,EL PASO,TX,79901,PL,X,,,",
    "ODD THING,3 BAY ST,WACO,TX,76701,ZZ,U,0805555555,,A",
    "FUTURE CORP,4 SEA ST,TYLER,TX,75701,CT,U,0806666666,2999-01-01T00:00:00.000,A",
]


def mapped(rows):
    data = (HEAD + "\n" + "\n".join(rows) + "\n").encode()
    kept, why = [], []
    for row in TEXAS.read(io.BytesIO(data)):
        try:
            kept.append(TEXAS.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


def test_the_query_never_asks_for_the_taxpayer_number():
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(TX_URL).query)
    assert urllib.parse.urlsplit(TX_URL).hostname == "data.texas.gov"
    assert "taxpayer_number" not in query["$select"][0]
    assert PROFILES["us-tx-franchise"] is TEXAS


def test_texas_keeps_registered_entities_of_reviewed_types_only():
    kept, why = mapped(ROWS)
    assert [r["registrationNumber"] for r in kept] == ["0801234567", "0009876543", "0806666666"]
    assert "incorporationDate" not in kept[2]  # a charter date after today is left out
    assert why == ["may be a person (sole owner, estate, partnership, joint venture or trust)",
                   "may be a person (sole owner, estate, partnership, joint venture or trust)",
                   "no Secretary of State file number", "entity type not reviewed: ZZ"]


def test_texas_a_domestic_and_a_foreign_record():
    (llc, foreign, _future), _ = mapped(ROWS)
    assert llc["directoryId"] == mint("US", "RA000637", "0801234567")
    assert llc["legalForm"] == "Texas limited liability company" and llc["legalJurisdiction"] == "US-TX"
    assert llc["legalStatus"] == "Active" and llc["incorporationDate"] == "2015-04-01"
    assert llc["legalAddress"] == {"addressLines": ["100 CONGRESS AVE"], "city": "AUSTIN", "region": "TX",
                                   "postalCode": "78701", "country": "US"}
    assert foreign["legalForm"] == "Foreign profit corporation" and "legalJurisdiction" not in foreign
    assert foreign["legalStatus"] == "Forfeited franchise tax"
    assert "incorporationDate" not in foreign  # a certificate of authority's date isn't its incorporation
