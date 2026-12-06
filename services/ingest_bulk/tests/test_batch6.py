"""Batch 6: Norway (Brønnøysund), Czechia (RES), US FDIC and NCUA, on trial. Files are synthetic, in the layouts the
publishers document; the first trial run confirms them (a mismatch names the columns, never values)."""

import gzip
import io
import json
import zipfile
from datetime import date

from lc_core.directory_id import mint
from lc_ingest.bulk_batch6 import CZECHIA_RES, FDIC, NCUA, NORWAY, ncua_locate, ncua_quarters
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES


def mapped(profile, f):
    kept, why = [], []
    for row in profile.read(f):
        try:
            kept.append(profile.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


NO_CSV = ('"organisasjonsnummer","navn","organisasjonsform.kode","organisasjonsform.beskrivelse",'
          '"registreringsdatoEnhetsregisteret","stiftelsesdato","forretningsadresse.adresse","forretningsadresse.postnummer",'
          '"forretningsadresse.poststed","forretningsadresse.landkode","naeringskode1.kode","konkurs","underAvvikling",'
          '"epostadresse","telefon"\n'
          '"923609016","EQUINOR ASA","ASA","Allmennaksjeselskap","1995-03-12","1972-09-18","Forusbeen 50","4035",'
          '"STAVANGER","NO","06.100","false","false","x@example.no","+47 51 99 00 00"\n'
          '"912345678","OLA NORDMANN","ENK","Enkeltpersonforetak","2015-01-01","","Gata 1","0150","OSLO","NO","",'
          '"false","false","ola@example.no","99999999"\n'
          '"998877665","GAMMEL AS","AS","Aksjeselskap","2001-01-01","","","","","","","true","false","",""\n')


def test_norway_skips_sole_proprietorships_and_never_reads_contacts():
    kept, why = mapped(NORWAY, io.BytesIO(gzip.compress(NO_CSV.encode())))
    assert [r["registrationNumber"] for r in kept] == ["923609016", "998877665"]
    assert why == ["a sole proprietorship (a person)"]
    eq, old = kept
    assert eq["directoryId"] == mint("NO", "RA000472", "923609016") and eq["legalForm"] == "Allmennaksjeselskap"
    assert eq["legalStatus"] == "Registrert" and eq["incorporationDate"] == "1972-09-18"
    assert eq["legalAddress"] == {"addressLines": ["Forusbeen 50"], "city": "STAVANGER", "postalCode": "4035", "country": "NO"}
    assert "x@example.no" not in json.dumps(eq) and old["legalStatus"] == "Konkurs"
    assert PROFILES["no-brreg"] is NORWAY


CZ_CSV = ("ICO,FIRMA,FORMA,DDATVZN,DDATZAN,ULICE_TEXT,CDOM,COR,OBEC_TEXT,COBCE_TEXT,PSC,TEXTADR,NACE\n"
          "00006947,Ministerstvo financí,325,1990-11-01,,Letenská,525,15,Praha,Malá Strana,11800,,84110\n"
          "12345678,Jan Novák,101,2010-05-05,,Dlouhá,1,,Brno,,60200,,47110\n"
          "87654321,,101,,2019-01-01,,,,,,,,\n"
          "24680246,STARÁ FIRMA s.r.o.,112,2001-01-01,2015-06-30,,,,Ostrava,,70200,,\n")


def test_czechia_skips_natural_persons_first():
    kept, why = mapped(CZECHIA_RES, io.BytesIO(CZ_CSV.encode()))
    assert [r["registrationNumber"] for r in kept] == ["00006947", "24680246"]
    assert why == ["a natural person (legal form 100-110)"] * 2
    mf, old = kept
    assert mf["legalStatus"] == "Aktivní" and mf["legalAddress"]["addressLines"] == ["Letenská 525/15"]
    assert old["legalStatus"] == "Zaniklý" and old["dissolutionDate"] == "2015-06-30"
    assert PROFILES["cz-csu-res"] is CZECHIA_RES


def test_fdic_reads_an_api_page():
    page = {"meta": {"total": 2}, "data": [
        {"data": {"CERT": 628, "NAME": "JPMorgan Chase Bank, National Association", "ACTIVE": 1, "ADDRESS": "1111 Polaris Pkwy",
                  "CITY": "Columbus", "STALP": "OH", "ZIP": "43240", "ESTYMD": "01/01/1824", "ENDEFYMD": "12/31/9999",
                  "BKCLASS": "N"}, "score": 0},
        {"data": {"CERT": 9999, "NAME": "Old Savings Bank", "ACTIVE": 0, "STALP": "TX", "ESTYMD": "05/05/1950",
                  "ENDEFYMD": "03/01/2009", "BKCLASS": "SB"}, "score": 0}]}
    kept, why = mapped(FDIC, io.BytesIO(json.dumps(page).encode()))
    assert why == []
    jpm, old = kept
    assert jpm["directoryId"] == mint("US", "US-FDIC", "628") and jpm["legalForm"] == "National bank"
    assert jpm["legalStatus"] == "Active" and jpm["incorporationDate"] == "1824-01-01" and "dissolutionDate" not in jpm
    assert old["legalStatus"] == "Inactive" and old["dissolutionDate"] == "2009-03-01"
    assert len(FDIC.parts) == 5


def test_ncua_reads_foicu_from_the_zip_and_finds_the_newest_quarter():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("AcctDesc.txt", "Account,Desc\nACCT_010,Total assets\n")
        z.writestr("FOICU.txt", 'CU_NUMBER,CU_NAME,STREET,CITY,STATE,ZIP_CODE,CU_TYPE\n'
                                '5536,NAVY FEDERAL CREDIT UNION,820 Follin Lane,Vienna,VA,22180,1\n')
    out.seek(0)
    (cu,), why = mapped(NCUA, out)
    assert why == [] and cu["legalForm"] == "Federal credit union" and cu["legalJurisdiction"] == "US-VA"
    assert ncua_quarters(date(2027, 1, 10), 2) == [(2026, 12), (2026, 9)]

    class Gateway:
        def __init__(self):
            self.asked = []

        def open(self, url, method="GET"):
            self.asked.append(url)
            if "2026-09" not in url:
                raise OSError("404")

            class Conn:
                def close(self):
                    pass
            return Conn(), None

    g = Gateway()
    assert ncua_locate(g, date(2026, 12, 5)) == ("2026-09", "https://ncua.gov/files/publications/analysis/call-report-data-2026-09.zip")


def test_an_fdic_page_without_a_data_list_names_what_came_back():
    import pytest

    with pytest.raises(ValueError, match=r"no data list \(it holds \['error', 'meta'\]; bad field"):
        list(FDIC.read(io.BytesIO(json.dumps({"meta": {}, "error": "bad field"}).encode())))
    assert list(FDIC.read(io.BytesIO(json.dumps({"meta": {"total": 27000}, "data": []}).encode()))) == []  # a page past the end
