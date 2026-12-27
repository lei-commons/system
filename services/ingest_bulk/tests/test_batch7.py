"""Batch 7, owner-supplied (data-downloads' tools/clean_ia.py and clean_chbl.py), on trial: Iowa's active business
entities and Basel-Landschaft's Zefix extract. The bundles are synthetic, in the cleaned layouts."""

import io
import tarfile

from lc_core.directory_id import mint
from lc_ingest.bulk_batch7 import BASEL_LANDSCHAFT, IOWA
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES


def bundle(files: dict):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    out.seek(0)
    return out


def mapped(profile, files):
    kept, why = [], []
    for row in profile.read(bundle(files)):
        try:
            kept.append(profile.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


IA_HEAD = "corp_number,name,type,effective_date,address_1,address_2,city,state,zip,country\n"
IA = {
    "ia/manifest.csv": "path,rows,original_file,original_sha256\n",
    "ia/register/2026-12-01/entities-01.csv": IA_HEAD + "1,OLD SNAPSHOT LLC,34 - DOMESTIC LIMITED LIABILITY COMPANY,,,,,,,\n",
    "ia/register/2026-12-15/entities-01.csv": IA_HEAD
    + "123,ACME LLC,34 - DOMESTIC LIMITED LIABILITY COMPANY,2010-05-04,1 Main St,Suite 2,Des Moines,IA,50309,USA\n"
    + "456,BIG CORP,11 - FOREIGN PROFIT,1999-01-02,9 Elm St,,Chicago,IL,60601,USA\n"
    + "789,SMITH & JONES,43 - GENERAL PARTNERSHIP,2001-01-01,,,,,,\n"
    + "790,FUTURE INC,10 - DOMESTIC PROFIT,2099-01-01,,,Ames,IA,50010,USA\n",
}


def test_iowa_reads_only_the_latest_snapshot_of_the_owner_supplied_bundle():
    assert IOWA.locate is not None and IOWA.fetch is not None and IOWA.file_url == ""
    assert PROFILES["us-ia-sos"] is IOWA
    kept, why = mapped(IOWA, IA)
    assert [r["registrationNumber"] for r in kept] == ["123", "456", "790"]
    assert why == ["a general partnership (partners may be people)"]


def test_iowa_records():
    (acme, big, future), _ = mapped(IOWA, IA)
    assert acme["directoryId"] == mint("US", "US-IA-SOS", "123") and acme["legalForm"] == "DOMESTIC LIMITED LIABILITY COMPANY"
    assert acme["legalJurisdiction"] == "US-IA" and acme["incorporationDate"] == "2010-05-04"
    assert acme["legalStatus"] == "Active"
    assert acme["legalAddress"] == {"addressLines": ["1 Main St", "Suite 2"], "city": "DES MOINES", "region": "IA",
                                    "postalCode": "50309", "country": "US"}
    # A foreign entity: its Iowa date is its authority to do business, not its incorporation.
    assert "legalJurisdiction" not in big and "incorporationDate" not in big
    assert "incorporationDate" not in future  # a date after today is left out



def test_iowa_reads_the_home_office_country_of_foreign_entities():
    """2026-12-27 trial: 533 foreign entities were anomalous (neither a jurisdiction nor a country): only USA, CAN
    and GBR were read, and a home office with no street or city kept no address at all."""
    from datetime import date

    from lc_ingest.bulk_batch7 import ia_country, ia_record
    from lc_ingest.repair import Screen

    assert ia_country("USA", "IL") == "US" and ia_country("DEU", "") == "DE" and ia_country("JPN", "") == "JP"
    assert ia_country("Germany", "") == "DE" and ia_country("", "NE") == "US"
    assert ia_country("", "") == "" and ia_country("XYZ", "") == "" and ia_country("", "ON") == ""
    base = {"corp_number": "45260", "name": "OVERSEAS GMBH", "type": "12 - FOREIGN PROFIT"}
    overseas = ia_record({**base, "country": "DEU"})
    assert overseas["legalAddress"] == {"country": "DE"} and not overseas.get("legalJurisdiction")
    blank_country = ia_record({**base, "address_1": "1 Main St", "city": "Omaha", "state": "NE", "zip": "68102"})
    assert blank_country["legalAddress"]["country"] == "US" and blank_country["legalAddress"]["region"] == "NE"
    for record in (overseas, blank_country):
        assert Screen(date(2026, 12, 27)).record(record) is not None
    nowhere = ia_record(base)
    assert not nowhere.get("legalAddress")  # nothing says where it is: still anomalous, never guessed


CH_HEAD = "uid,name,form_code,form,status,street,house_number,postcode,town,seat\n"
CH = {
    "chbl/manifest.csv": "path,rows,original_file,original_sha256\n",
    "chbl/register/2026-12-16/entities-01.csv": CH_HEAD
    + "CHE101234567,Muster AG,3,Aktiengesellschaft (AG),ACTIVE,Hauptstrasse,12,4410,Liestal,Liestal\n"
    + "CHE109876543,Alte GmbH in Liquidation,4,Gesellschaft mit beschränkter Haftung (GmbH),BEING_CANCELLED,,,4153,Reinach,Reinach (BL)\n"
    + "CHE111111111,Hans Muster,1,Einzelunternehmen,ACTIVE,,,,,\n"
    + "CHE22,Kaputt AG,3,Aktiengesellschaft (AG),ACTIVE,,,,,\n",
}


def test_basel_landschaft_skips_possible_people_and_formats_the_uid():
    assert PROFILES["ch-bl-zefix"] is BASEL_LANDSCHAFT and BASEL_LANDSCHAFT.file_url == ""
    kept, why = mapped(BASEL_LANDSCHAFT, CH)
    assert [r["registrationNumber"] for r in kept] == ["CHE-101.234.567", "CHE-109.876.543"]
    assert why == ["a sole proprietorship, partnership or family community (may be people)", "no UID or name"]
    ag, old = kept
    assert ag["directoryId"] == mint("CH", "CH-UID", "CHE-101.234.567") and ag["legalJurisdiction"] == "CH"
    assert ag["legalForm"] == "Aktiengesellschaft (AG)" and ag["legalStatus"] == "ACTIVE"
    assert ag["legalAddress"] == {"addressLines": ["Hauptstrasse 12"], "city": "Liestal", "region": "CH-BL",
                                  "postalCode": "4410", "country": "CH"}
    assert old["legalStatus"] == "BEING_CANCELLED" and old["legalAddress"]["city"] == "Reinach"
