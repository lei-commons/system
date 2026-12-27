"""Country names as registers write them (the production replay of 2026-12-26: about 40,000 records had neither a
jurisdiction nor a country because the mappers left these out)."""

import pytest
from lc_ingest.countries import (ALPHA3, CODES, alpha3_code, country_code, french_country, japanese_country,
                                 jurisdiction_of)


@pytest.mark.parametrize("text,code", [("CANADA", "CA"), ("Cayman Islands", "KY"), ("Korea, Republic of", "KR"),
                                       ("THE NETHERLANDS", "NL"), ("England", "GB"), ("GB", "GB"), ("British Virgin Islands", "VG"),
                                       ("Côte d'Ivoire", "CI"), ("", None), ("Atlantis", None), ("ZZ", None), ("Georgia", None)])
def test_country_code(text, code):
    assert country_code(text) == code


@pytest.mark.parametrize("text,code", [("ONTARIO, CANADA", "CA-ON"), ("Canada - British Columbia", "CA-BC"), ("QUEBEC", "CA-QC"),
                                       ("Bermuda", "BM"), ("LONDON, UNITED KINGDOM", "GB"), ("Somewhere, Nowhere", None)])
def test_jurisdiction_of(text, code):
    assert jurisdiction_of(text) == code


@pytest.mark.parametrize("address,code", [("アメリカ合衆国デラウェア州ウィルミントン", "US"), ("インドネシア共和国ジャカルタ", "ID"),
                                          ("インドムンバイ", "IN"), ("英領ケイマン諸島グランドケイマン", "KY"), ("東京都千代田区", None), ("", None)])
def test_japanese_country(address, code):
    assert japanese_country(address) == code


def test_the_mappers_keep_a_foreign_country():
    from lc_ingest.bulk_batch3 import nppes_record
    from lc_ingest.registers import ny_record
    from lc_ingest.socrata import co_record, us_jurisdiction

    assert us_jurisdiction("Delaware") == "US-DE" and us_jurisdiction("ONTARIO, CANADA") == "CA-ON"
    ny = ny_record({"dos_id": "1", "current_entity_name": "ACME LIMITED", "jurisdiction": "CANADA", "location_state": "ON"})
    assert ny["legalJurisdiction"] == "CA"
    co = co_record({"entitytype": "FPC", "entityid": "1", "entityname": "ACME", "jurisdictonofformation": "Cayman Islands",
                    "principalcity": "George Town", "principalstate": "", "principalcountry": "Cayman Islands"})
    assert co["legalJurisdiction"] == "KY" and co["legalAddress"]["country"] == "KY"
    nppes = nppes_record({"type": "2", "npi": "1234567890", "name": "CLINIC", "country": "CA", "city": "TORONTO"})
    assert nppes["legalAddress"] == {"country": "CA"}



def test_alpha3_codes_cover_the_table_and_read_only_codes():
    assert set(ALPHA3.values()) == CODES  # every code in the table, each once
    assert alpha3_code("USA") == "US" and alpha3_code(" deu ") == "DE" and alpha3_code("CYM") == "KY"
    assert alpha3_code("XYZ") is None and alpha3_code("Germany") is None and alpha3_code("") is None


def test_french_country_names():
    assert french_country("ÉTATS-UNIS") == "US" and french_country("Etats-Unis d'Amerique") == "US"
    assert french_country("Royaume-Uni") == "GB" and french_country("ÎLES CAÏMANS") == "KY"
    assert french_country("Allemagne") == "DE" and french_country("Germany") == "DE"  # English still works
    assert french_country("EU") is None and french_country("Delaware") is None and french_country("") is None
