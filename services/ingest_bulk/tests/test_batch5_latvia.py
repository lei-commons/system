"""Latvia's Register of Enterprises, owner-supplied (data-downloads' tools/clean_lv.py), on trial. The bundle is
synthetic, in the cleaned layout."""

import io
import tarfile

from lc_core.directory_id import mint
from lc_ingest.bulk_batch5 import LATVIA
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES

HEAD = "regcode,name,type,type_text,registered,terminated,address,postcode\n"
FILES = {
    "lv/manifest.csv": "path,rows,original_file,original_sha256\n",
    "lv/register/2026-12-04/entities-01.csv": HEAD
    + "000300183,Vecais uzņēmums,VU,Valsts uzņēmums,1991-01-01,1998-05-05,,\n"
    + "40003000001,\"SIA \"\"Ozoli\"\"\",SIA,Sabiedrība ar ierobežotu atbildību,1995-03-01,,\"Rīga, Brīvības iela 1\",LV-1010\n"
    + "40008000002,\"Biedrība \"\"Zaļā josta\"\"\",BDR,Biedrība,2001-06-15,2020-01-31,\"Jelgava, Lielā iela 2\",LV-3001\n"
    + "40001000003,IK X,IK,Individuālais komersants,2010-01-01,,,\n"
    + "40001000005,Kaut kas,XYZ,Nezināms,2015-05-05,,,\n",
}


def bundle():
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, text in FILES.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    out.seek(0)
    return out


def mapped():
    kept, why = [], []
    for row in LATVIA.read(bundle()):
        try:
            kept.append(LATVIA.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


def test_latvia_reads_the_owner_supplied_bundle_never_the_internet():
    assert LATVIA.locate is not None and LATVIA.fetch is not None and LATVIA.file_url == ""
    assert PROFILES["lv-ur"] is LATVIA


def test_latvia_keeps_legal_persons_and_skips_people_s_businesses():
    kept, why = mapped()
    assert [r["registrationNumber"] for r in kept] == ["000300183", "40003000001", "40008000002"]
    assert why == ["a person's business (individual merchant, farm or fishing holding)", "entity type not reviewed: XYZ"]


def test_latvia_a_record_and_a_removed_one():
    (old, sia, bdr), _ = mapped()
    assert sia["directoryId"] == mint("LV", "RA000423", "40003000001")
    assert sia["legalName"] == 'SIA "Ozoli"' and sia["legalForm"] == "Sabiedrība ar ierobežotu atbildību"
    assert sia["legalStatus"] == "Registered" and sia["incorporationDate"] == "1995-03-01"
    assert sia["legalAddress"] == {"addressLines": ["Rīga, Brīvības iela 1"], "postalCode": "LV-1010", "country": "LV"}
    assert bdr["legalStatus"] == "Removed from the register" and bdr["dissolutionDate"] == "2020-01-31"
    assert old["registrationNumber"] == "000300183" and "legalAddress" not in old  # a 9-digit older registration


def test_latvia_never_maps_a_person_s_business():
    for kind in ("IK", "IND", "ZEM", "ZVJ", "GIM", "PRV", "ik"):
        try:
            LATVIA.record({"regcode": "40001000009", "name": "X", "type": kind})
        except Skip as exc:
            assert "person's business" in str(exc)
        else:
            raise AssertionError(f"{kind} was mapped")
