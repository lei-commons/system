"""Owner-supplied sources: the intake bundle, India's MCA reports, and the tidy-up of processed bundles."""

import io
import json
import tarfile
from collections import Counter
from datetime import date

import pytest

from lc_ingest.gleif import Skip
from lc_ingest.owner_supplied import (INDIA_MCA, IntakeEmpty, fetch_for, locate_for, mca_date, mca_read, mca_record, tidy)
from lc_ingest.pipeline import map_records
from lc_core.allowlist import AllowList
from lc_core.directory_id import mint

KEY = "a" * 40
OTHER = "b" * 40

FILES = {
    "mca/manifest.csv": "path,kind,month,rows\n",
    "mca/incorporated/2016-01/companies.csv":
        "cin,name,registered,class,category,sub_category,company_type,state,roc,activity_code,address\n"
        "U12345MH2016PTC123456,ALPHA TRADING PRIVATE LIMITED,2016-01-05,Private,Company limited by Shares,,"
        "Non-govt company,Maharashtra,RoC-Mumbai,46900,\"12 MG ROAD, ANDHERI EAST, MUMBAI 400069\"\n"
        "U99999DL2016PLC000001,BETA INFRA LIMITED,2016-01-09,Public,Company limited by Shares,,,,,,\n",
    "mca/incorporated/2016-01/llps.csv":
        "llpin,name,registered,state,roc,district,address\n"
        "AAA-1234,GAMMA ASSOCIATES LLP,2016-01-11,KARNATAKA,RoC-Bangalore,,\n",
    "mca/incorporated/2016-01/foreign-companies.csv":
        "fcrn,name,registered,office_type,country,state,activity_code,address\n"
        "F01234,DELTA GMBH,2016-01-20,BRANCH OFFICE,,Delhi,,\n",
    # The same company again in a later report: the first report's row stands.
    "mca/incorporated/2016-02/companies.csv":
        "cin,name,registered,class,category,sub_category,company_type,state,roc,activity_code,address\n"
        "U12345MH2016PTC123456,ALPHA TRADING PVT LTD,2016-02-01,Private,,,,,,,\n",
    "mca/struck-off/2023-10/companies.csv":
        "cin,name\nU99999DL2016PLC000001,BETA INFRA LIMITED\nU11111TN1999PTC022222,OLD MILLS PRIVATE LIMITED\n",
    "mca/struck-off/2023-11/llps.csv": "llpin,name\n",
    "mca/README.md": "# MCA\n",
}


def bundle(files=FILES) -> io.BytesIO:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, text in sorted(files.items()):
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    out.seek(0)
    return out


class Blob:
    def __init__(self, bucket, name):
        self.bucket, self.name = bucket, name

    def exists(self):
        return self.name in self.bucket.objects

    def download_as_bytes(self):
        return self.bucket.objects[self.name]

    def download_to_file(self, out):
        out.write(self.bucket.objects[self.name])

    def delete(self):
        del self.bucket.objects[self.name]


class Bucket:
    name = "lc-data"

    def __init__(self, objects):
        self.objects = dict(objects)

    def blob(self, name):
        return Blob(self, name)

    def list_blobs(self, prefix):
        return [Blob(self, n) for n in sorted(self.objects) if n.startswith(prefix)]


def pointer(key=KEY):
    return json.dumps({"key": key, "object": f"intake/in-mca/{key}.tar.gz", "commit": "c" * 40}).encode()


def records():
    return {r["id"]: r for r in mca_read(bundle())}


def test_each_company_once_with_the_strike_offs_applied():
    rows = records()
    assert set(rows) == {"U12345MH2016PTC123456", "U99999DL2016PLC000001", "AAA-1234", "F01234", "U11111TN1999PTC022222"}
    assert rows["U12345MH2016PTC123456"]["name"] == "ALPHA TRADING PRIVATE LIMITED"  # the first report's row
    assert rows["U99999DL2016PLC000001"]["struckOff"] == "2023-10"
    assert rows["U12345MH2016PTC123456"]["struckOff"] == ""
    # Registered before 2016, known only from the strike-off report.
    assert rows["U11111TN1999PTC022222"] == {"id": "U11111TN1999PTC022222", "kind": "company",
                                             "name": "OLD MILLS PRIVATE LIMITED", "struckOff": "2023-10"}


def test_a_company_maps_to_a_record_with_its_address_pin_and_activity():
    r = INDIA_MCA.record(records()["U12345MH2016PTC123456"])
    assert r["directoryId"] == mint("IN", "IN-MCA", "U12345MH2016PTC123456") and r["registrationNumber"] == "U12345MH2016PTC123456"
    assert r["legalForm"] == "Private - Company limited by shares"
    assert r["incorporationDate"] == "2016-01-05" and r["industryCodes"] == ["46900"]
    assert r["legalAddress"] == {"addressLines": ["12 MG ROAD, ANDHERI EAST, MUMBAI 400069"], "region": "Maharashtra",
                                 "postalCode": "400069", "country": "IN"}
    assert "legalStatus" not in r  # a registration report's status isn't today's


def test_struck_off_llp_and_foreign_company_records():
    rows = records()
    assert INDIA_MCA.record(rows["U99999DL2016PLC000001"])["legalStatus"] == "Struck Off"
    old = INDIA_MCA.record(rows["U11111TN1999PTC022222"])
    assert old["legalStatus"] == "Struck Off" and old["legalForm"] == "Company" and "legalAddress" not in old
    llp = INDIA_MCA.record(rows["AAA-1234"])
    assert llp["legalForm"] == "Limited Liability Partnership" and llp["legalAddress"] == {"region": "Karnataka", "country": "IN"}
    assert INDIA_MCA.record(rows["F01234"])["legalForm"] == "Foreign company (Branch Office)"


def test_mca_s_unknown_and_impossible_registration_dates_are_left_empty():
    today = date(2026, 12, 1)
    assert mca_date("2016-01-05", today) == "2016-01-05"
    assert mca_date("1111-11-11", today) is None  # MCA's "not known"
    assert mca_date("2027-03-01", today) is None  # after today
    assert mca_date("", today) is None and mca_date("not a date", today) is None
    r = mca_record({"kind": "company", "id": "U12345MH2016PTC123456", "name": "X", "registered": "1111-11-11"})
    assert "incorporationDate" not in r or r["incorporationDate"] is None


def test_a_row_without_a_valid_identifier_or_name_is_skipped():
    with pytest.raises(Skip):
        mca_record({"kind": "company", "id": "U123", "name": "X"})
    with pytest.raises(Skip):
        mca_record({"kind": "llp", "id": "AAA-1234", "name": ""})


def test_every_record_passes_the_field_allowlist():
    counts = Counter()
    mapped = list(map_records(mca_read(bundle()), counts, AllowList.load(), mapper=INDIA_MCA.record))
    assert len(mapped) == 5


def test_locate_names_the_bundle_current_json_points_at_and_fetch_copies_it():
    data = bundle().getvalue()
    bucket = Bucket({"intake/in-mca/current.json": pointer(), f"intake/in-mca/{KEY}.tar.gz": data})
    key, url = locate_for("in-mca", bucket)(None)
    assert (key, url) == (KEY, f"gs://lc-data/intake/in-mca/{KEY}.tar.gz")
    out = io.BytesIO()
    assert fetch_for(bucket)(None, url, out) == len(data) and out.getvalue() == data


def test_nothing_copied_yet_or_a_pointer_elsewhere_is_an_error():
    with pytest.raises(IntakeEmpty):
        locate_for("in-mca", Bucket({}))(None)
    bad = json.dumps({"key": KEY, "object": "snapshots/x.tar.gz"}).encode()
    with pytest.raises(IntakeEmpty):
        locate_for("in-mca", Bucket({"intake/in-mca/current.json": bad}))(None)


def test_tidy_keeps_the_current_bundle_on_trial_and_deletes_it_once_processed_in_production():
    objects = {"intake/in-mca/current.json": pointer(), f"intake/in-mca/{KEY}.tar.gz": b"new",
               f"intake/in-mca/{OTHER}.tar.gz": b"old", "intake/other/x.tar.gz": b"x"}
    events = []
    trial = Bucket(objects)
    assert tidy(trial, "in-mca", [f"{KEY} @abc"], production=False, log=events.append) == 1
    assert set(trial.objects) == {"intake/in-mca/current.json", f"intake/in-mca/{KEY}.tar.gz", "intake/other/x.tar.gz"}
    prod = Bucket(objects)
    assert tidy(prod, "in-mca", [KEY], production=True, log=events.append) == 2
    assert set(prod.objects) == {"intake/in-mca/current.json", "intake/other/x.tar.gz"}
    # Production before the bundle is processed (a failed run) keeps it.
    waiting = Bucket(objects)
    assert tidy(waiting, "in-mca", [], production=True, log=events.append) == 1
    assert f"intake/in-mca/{KEY}.tar.gz" in waiting.objects
    assert events[0] == {"event": "intake-tidied", "source": "in-mca", "objects": 1}


@pytest.mark.parametrize("raw,form", [("Private", "Private"), ("Private Company", "Private"), ("PUBLIC", "Public"),
                                      ("Private(One Person Company)", "One Person Company"),
                                      ("Private One Person", "One Person Company"), ("One Person Company", "One Person Company")])
def test_the_class_reads_the_same_whatever_the_years_spelling(raw, form):
    assert mca_record({"kind": "company", "id": "U12345MH2016PTC123456", "name": "A", "class": raw})["legalForm"] == form


MASTER = {
    **FILES,
    "mca/master/2026-11-27/companies-01.csv":
        "cin,name,registered,class,category,sub_category,status,state,roc,pin,address\n"
        "L17110MH1907PLC000123,OLD TEXTILE MILLS LIMITED,1907-05-01,Public,Company limited by shares,"
        "Non-government company,Active,Maharashtra,ROC Mumbai,400001,\"1 MILL ROAD, MUMBAI\"\n"
        "U12345MH2016PTC123456,ALPHA TRADING PRIVATE LIMITED,2016-01-05,Private,Company limited by shares,"
        "Non-government company,Amalgamated,Maharashtra,ROC Mumbai,400069,\"12 MG ROAD, ANDHERI EAST\"\n",
    "mca/master/2026-11-27/companies-02.csv":
        "cin,name,registered,class,category,sub_category,status,state,roc,pin,address\n"
        "U99999DL2016PLC000001,BETA INFRA LIMITED,2016-01-09,Public,Company limited by shares,,Strike Off,Delhi,"
        "ROC Delhi,,\n",
    "mca/master/2026-11-27/llps-01.csv":
        "llpin,name,registered,status,state,roc,district,address\n"
        "AAA-1234,GAMMA ASSOCIATES LLP,2016-01-11,Active,Karnataka,ROC Bangalore,Bengaluru,\"5 MAIN ROAD, 560001\"\n",
    # An earlier snapshot is never read.
    "mca/master/2026-10-01/companies-01.csv":
        "cin,name,registered,class,category,sub_category,status,state,roc,pin,address\n"
        "U00000KA2010PTC000009,GONE BEFORE PRIVATE LIMITED,2010-01-01,Private,,,Active,,,,\n",
}


def test_the_master_snapshot_comes_first_and_each_company_is_listed_once():
    rows = list(mca_read(bundle(MASTER)))
    ids = [r["id"] for r in rows]
    assert len(ids) == len(set(ids)) == 6
    assert "U00000KA2010PTC000009" not in ids  # only the latest snapshot
    by = {r["id"]: r for r in rows}
    assert by["U12345MH2016PTC123456"]["master"] and by["AAA-1234"]["master"]
    assert not by["F01234"].get("master")  # not in the master: from its report
    alpha = INDIA_MCA.record(by["U12345MH2016PTC123456"])
    assert alpha["legalStatus"] == "Amalgamated"  # today's status, in MCA's words
    assert alpha["industryCodes"] == ["12345"]  # from the CIN when no report gives a code
    old = INDIA_MCA.record(by["L17110MH1907PLC000123"])
    assert old["incorporationDate"] == "1907-05-01" and old["legalForm"] == "Public - Company limited by shares"
    assert old["legalAddress"] == {"addressLines": ["1 MILL ROAD, MUMBAI"], "region": "Maharashtra",
                                   "postalCode": "400001", "country": "IN"}
    # The master's "Strike Off" stands over the strike-off report; a company only a report lists is struck off.
    assert INDIA_MCA.record(by["U99999DL2016PLC000001"])["legalStatus"] == "Strike Off"
    assert INDIA_MCA.record(by["U11111TN1999PTC022222"])["legalStatus"] == "Struck Off"
    assert INDIA_MCA.record(by["AAA-1234"])["legalAddress"]["postalCode"] == "560001"


CHANGED_CIN = {
    "mca/master/2026-11-28/companies-01.csv":
        "cin,name,registered,class,category,sub_category,status,state,roc,pin,address\n"
        # Registered as a not-for-profit (NPL, activity 85300); the master lists it under its later CIN.
        "U70200KA2020PTC132336,EXAMPLE INDIA PRIVATE LIMITED,2020-02-05,Private,,,Strike Off,Karnataka,,,\n"
        # Two master companies share state, year and number: a report CIN matching them is not guessed at.
        "U11111DL2017PTC300001,FIRST TWIN PRIVATE LIMITED,2017-03-01,Private,,,Active,Delhi,,,\n"
        "L22222DL2017PLC300001,SECOND TWIN LIMITED,2017-03-01,Public,,,Active,Delhi,,,\n",
    "mca/incorporated/2020-02/companies.csv":
        "cin,name,registered,class,category,sub_category,company_type,state,roc,activity_code,address\n"
        "U85300KA2020NPL132336,EXAMPLE INDIA FOUNDATION,2020-02-05,Private,,,,Karnataka,,85300,\n"
        "U33333DL2017PTC300001,THIRD TWIN PRIVATE LIMITED,2017-03-01,Private,,,,Delhi,,33333,\n"
        "U44444KA2020PTC132337,NEXT NUMBER PRIVATE LIMITED,2020-02-06,Private,,,,Karnataka,,44444,\n",
    "mca/struck-off/2024-01/companies.csv":
        "cin,name\nU85300KA2020NPL132336,EXAMPLE INDIA FOUNDATION\nU55555KA2020PTC132336,EXAMPLE AGAIN\n"
        "U66666TN2001PTC047000,ONLY STRUCK OFF PRIVATE LIMITED\n",
}


def test_a_company_the_master_lists_under_a_changed_cin_is_listed_once():
    ids = [r["id"] for r in mca_read(bundle(CHANGED_CIN))]
    assert sorted(ids) == sorted([
        "U70200KA2020PTC132336", "U11111DL2017PTC300001", "L22222DL2017PLC300001",  # the master
        "U33333DL2017PTC300001",   # matches two master companies: kept, not guessed at
        "U44444KA2020PTC132337",   # another registration number
        "U66666TN2001PTC047000",   # known from a strike-off report alone
    ])


@pytest.mark.parametrize("raw,category", [("Company limited by Shares", "Company limited by shares"),
                                          ("Company Limted by Shares", "Company limited by shares"),
                                          ("Companies Limited by Shares", "Company limited by shares"),
                                          ("Company Limited By Share", "Company limited by shares"),
                                          ("Company Limjted By Guarentee", "Company limited by guarantee"),
                                          ("Unlimited Liability", "Unlimited company")])
def test_a_category_reads_the_same_whatever_the_reports_spelling(raw, category):
    form = mca_record({"kind": "company", "id": "U12345MH2016PTC123456", "name": "A", "class": "Private",
                       "category": raw})["legalForm"]
    assert form == f"Private - {category}"


def test_every_status_word_of_the_master_data_has_a_category():
    from lc_core.status import default

    words = ["Active", "Strike Off", "Amalgamated", "Under process of striking off", "Converted to LLP",
             "Dissolved (Liquidated)", "Under Liquidation", "Inactive for e-filing", "Dormant under section 455",
             "Converted and Dissolved", "Under CIRP", "Converted to CMP and Dissolved", "Dissolved under section 59(8)",
             "Dissolved under section 54", "Strike Off-AwaitingPublication", "Inactive", "Dissolved",
             "Not available for efiling", "Vanished", "Converted to LLP and Dissolved", "Unclassified",
             "Not available for E-filing", "Struck Off"]
    status = default()
    assert [w for w in words if not status.category("in-mca", w)[1]] == []


# ---- Ukraine (ua-edr) ----

UA_HEAD = "edrpou,name,short_name,form,status,registered,terminated\n"
UA_FILES = {
    "ua/manifest.csv": "path,rows,original_file,original_sha256\n",
    "ua/register/2026-10-01/entities-01.csv": UA_HEAD + "00000001,OLD,,,зареєстровано,2001-01-01,\n",
    "ua/register/2026-11-10/entities-01.csv": UA_HEAD
    + "00032129,\"АКЦІОНЕРНЕ ТОВАРИСТВО \"\"БАНК\"\"\",АТ БАНК,АКЦІОНЕРНЕ ТОВАРИСТВО,зареєстровано,1991-10-14,\n"
    + "12345678,\"ТОВ \"\"ЛІС\"\"\",,ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ,припинено,2005-03-01,2019-07-02\n",
    "ua/register/2026-11-10/entities-02.csv": UA_HEAD + "1234,NO CODE,,,,,\n",
    "ua/README.md": "# UA\n",
}


def test_ukraine_reads_the_latest_snapshot_and_maps_each_entity():
    from lc_ingest.owner_supplied import UKRAINE, ua_read

    rows = list(ua_read(bundle(UA_FILES)))
    assert [r["edrpou"] for r in rows] == ["00032129", "12345678", "1234"]  # the 2026-10-01 snapshot is ignored
    kept, why = [], []
    for row in rows:
        try:
            kept.append(UKRAINE.record(row))
        except Skip as exc:
            why.append(str(exc))
    assert why == ["no code or name"]
    bank, forest = kept
    assert bank["directoryId"] == mint("UA", "RA000567", "00032129") and bank["registrationNumber"] == "00032129"
    assert bank["legalName"] == 'АКЦІОНЕРНЕ ТОВАРИСТВО "БАНК"' and bank["otherNames"] == ["АТ БАНК"]
    assert bank["legalStatus"] == "зареєстровано" and bank["incorporationDate"] == "1991-10-14"
    assert forest["dissolutionDate"] == "2019-07-02" and "otherNames" not in forest
    assert UKRAINE.locate is not None and UKRAINE.fetch is not None  # read from intake/ua-edr/, never the internet


def test_ukraine_leaves_out_dates_that_cannot_be_right():
    from lc_ingest.owner_supplied import ua_date

    today = date(2026, 12, 5)
    assert ua_date("1991-10-14", today) == "1991-10-14"
    assert ua_date("0001-01-01", today) is None and ua_date("1111-11-11", today) is None
    assert ua_date("2027-01-01", today) is None and ua_date("", today) is None
