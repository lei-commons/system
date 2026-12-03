"""Latvia's Register of Enterprises (data.gov.lv, CC0), on trial. The file is synthetic, in the layout the register
documents; the first trial run confirms it (a mismatch names the columns, never values)."""

import io

from lc_core.directory_id import mint
from lc_ingest.bulk_batch5 import LATVIA
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES

LV = ("regcode;sepa;name;regtype;regtype_text;type;type_text;registered;terminated;closed;address;index\n"
      "40003000001;LV00ZZZ40003000001;SIA \"Ozoli\";K;Komercreģistrs;SIA;Sabiedrība ar ierobežotu atbildību;"
      "1995-03-01;;;Rīga, Brīvības iela 1;LV-1010\n"
      "40008000002;;Biedrība \"Zaļā josta\";B;Biedrību un nodibinājumu reģistrs;BDR;Biedrība;2001-06-15;2020-01-31;K;"
      "Jelgava, Lielā iela 2;LV-3001\n"
      "40001000003;;IK \"Jānis Bērziņš\";K;Komercreģistrs;IK;Individuālais komersants;2010-01-01;;;Cēsis, Ausekļa 3;LV-4101\n"
      "40001000004;;Zemnieku saimniecība \"Kalni\";K;Komercreģistrs;ZEM;Zemnieku saimniecība;1992-05-05;;;;\n"
      "40001000005;;Kaut kas;K;Komercreģistrs;XYZ;Nezināms;2015-05-05;;;;\n")


def mapped(text):
    kept, why = [], []
    for row in LATVIA.read(io.BytesIO(text.encode("utf-8"))):
        try:
            kept.append(LATVIA.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


def test_latvia_keeps_legal_subjects_and_skips_people_s_businesses_first():
    kept, why = mapped(LV)
    assert [r["registrationNumber"] for r in kept] == ["40003000001", "40008000002"]
    assert why.count("a person's business (individual merchant, farm or fishing holding)") == 2
    assert "entity type not reviewed: XYZ" in why
    assert PROFILES["lv-ur"] is LATVIA


def test_latvia_a_record_and_a_removed_one():
    (sia, bdr), _ = mapped(LV)
    assert sia["directoryId"] == mint("LV", "RA000423", "40003000001")
    assert sia["legalName"] == 'SIA "Ozoli"' and sia["legalForm"] == "Sabiedrība ar ierobežotu atbildību"
    assert sia["legalStatus"] == "Registered" and sia["incorporationDate"] == "1995-03-01"
    assert sia["legalAddress"] == {"addressLines": ["Rīga, Brīvības iela 1"], "postalCode": "LV-1010", "country": "LV"}
    assert "dissolutionDate" not in sia
    assert bdr["legalStatus"] == "Removed from the register" and bdr["dissolutionDate"] == "2020-01-31"


def test_latvia_never_maps_an_individual_merchant():
    for kind in ("IK", "ZEM", "ZVS", "ik"):
        try:
            LATVIA.record({"number": "40001000009", "name": "X", "type": kind})
        except Skip as exc:
            assert "person's business" in str(exc)
        else:
            raise AssertionError(f"{kind} was mapped")
