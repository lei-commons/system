"""Batch 8, owner-supplied (data-downloads' tools/clean_se.py and clean_il.py), on trial: Sweden's Bolagsverket bulk
file and Israel's amutot and public-benefit companies. The bundles are synthetic, in the cleaned layouts."""

import io
import tarfile

import pytest
from lc_core.directory_id import mint
from lc_core.status import default
from lc_ingest.bulk_batch8 import ISRAEL_NPO, SWEDEN, se_status
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES


def category(source, word):
    found, mapped = default().category(source, word)
    assert mapped, f"{source}: {word!r} is not in config/status.yaml"
    return found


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


SE_HEAD = "orgnr,name,other_names,form,registered,deregistered,deregistration_reason,procedures,street,postcode,town\n"
SE = {
    "se/manifest.csv": "path,rows,original_file,original_sha256\n",
    "se/register/2026-12-01/entities-01.csv": SE_HEAD + "5560000001,GAMMAL AB,,AB,2001-01-01,,,,,,\n",
    "se/register/2026-12-13/entities-01.csv": SE_HEAD
    + "5560360793,Exempel Aktiebolag,Exempel AB|Old Name AB,AB,1950-05-04,,,,Storgatan 1,11122,STOCKHOLM\n"
    + "5561111111,Konkursbolaget AB,,AB,2010-02-03,,,KK|LI,,,\n"
    + "5562222222,Uppköpt AB,,AB,1999-09-09,2015-06-30,FUAV,,,,\n"
    + "5163333333,Foreign Ltd filial i Sverige,,FL,2005-01-01,,,,Box 1,10001,GÖTEBORG\n"
    + "9690000000,Andersson & Berg HB,,HB,2001-01-01,,,,,,\n"
    + "8020000000,Okänd form,,XYZ,2001-01-01,,,,,,\n"
    + "5564444444,Framtid AB,,AB,2099-01-01,,,,,,\n",
}


def test_sweden_reads_only_the_latest_snapshot_and_skips_people_and_unreviewed_forms():
    assert SWEDEN.locate is not None and SWEDEN.fetch is not None and SWEDEN.file_url == ""
    assert PROFILES["se-bolagsverket"] is SWEDEN
    kept, why = mapped(SWEDEN, SE)
    assert [r["registrationNumber"] for r in kept] == ["5560360793", "5561111111", "5562222222", "5163333333",
                                                      "5564444444"]
    assert why == ["a sole trader or a trading or limited partnership (people)", "organisation form not reviewed: XYZ"]


def test_sweden_records():
    (ab, bankrupt, merged, branch, future), _ = mapped(SWEDEN, SE)
    assert ab["directoryId"] == mint("SE", "SE-BOLAGSVERKET", "5560360793")
    assert ab["legalForm"] == "Aktiebolag" and ab["legalJurisdiction"] == "SE"
    assert ab["otherNames"] == ["Exempel AB", "Old Name AB"] and ab["incorporationDate"] == "1950-05-04"
    assert ab["legalStatus"] == "Registrerad"
    assert ab["legalAddress"] == {"addressLines": ["Storgatan 1"], "city": "STOCKHOLM", "postalCode": "11122",
                                  "country": "SE"}
    assert bankrupt["legalStatus"] == "Konkurs"
    assert merged["legalStatus"] == "Avregistrerad: FUAV" and merged["dissolutionDate"] == "2015-06-30"
    # A foreign company's branch: no Swedish jurisdiction, and its registration is not an incorporation.
    assert "legalJurisdiction" not in branch and "incorporationDate" not in branch
    assert "incorporationDate" not in future  # a date after today is left out


def test_sweden_status_words_are_all_mapped():
    words = {se_status({"deregistered": "2020-01-01", "deregistration_reason": r}) for r in
             ("FUAV", "DELAV", "OMAV", "OMBAB", "KKAV", "LIAV", "UTLKKLI", "VERKUPP", "AKEJH", "BABAKEJH", "OVERK",
              "ARSEED", "VDSAK", "AVREG", "DOM", "GROMAV", "")}
    words |= {se_status({"procedures": p}) for p in ("", "LI", "KK|LI", "FR", "AC", "FUOL", "DEOT", "GROM")}
    assert all(category("se-bolagsverket", w) != "unknown" for w in words)
    assert category("se-bolagsverket", "Avregistrerad: FUAV") == "merged"
    assert category("se-bolagsverket", "Konkurs") == "in-liquidation"


IL_HEAD = "number,kind,name_he,name_en,registered,status,status_date,street,house_number,postcode,town\n"
IL = {
    "il/manifest.csv": "path,rows,original_file,original_sha256\n",
    "il/register/2026-12-20/entities-01.csv": IL_HEAD
    + "580000011,amuta,עמותת דוגמה,Example Association,1990-03-04,רשומה,2019-04-09,הרצל,10,6100001,תל אביב\n"
    + "510006513,public-benefit-company,ישיבת דוגמה בע~מ (חל~צ),,2013-06-03,פעילה,,,,,בני ברק\n"
    + "580000029,amuta,עמותה שנמחקה,,1985-01-01,נמחקה,2001-01-01,,,,\n"
    + "1234567890,amuta,מספר שגוי,,,,,,,,\n"
    + "580000037,other,סוג אחר,,,,,,,,\n",
}


def test_israel_records():
    assert PROFILES["il-ica-npo"] is ISRAEL_NPO and ISRAEL_NPO.file_url == ""
    kept, why = mapped(ISRAEL_NPO, IL)
    assert [r["registrationNumber"] for r in kept] == ["580000011", "510006513", "580000029"]
    assert why == ["no corporation number or name", "kind not reviewed: other"]
    amuta, pbc, gone = kept
    assert amuta["directoryId"] == mint("IL", "IL-ICA", "580000011") and amuta["legalForm"] == "עמותה"
    assert amuta["legalName"] == "עמותת דוגמה" and amuta["otherNames"] == ["Example Association"]
    assert amuta["incorporationDate"] == "1990-03-04" and amuta["legalJurisdiction"] == "IL"
    assert amuta["legalAddress"] == {"addressLines": ["הרצל 10"], "city": "תל אביב", "postalCode": "6100001",
                                     "country": "IL"}
    assert pbc["legalForm"] == 'חברה לתועלת הציבור (חל"צ)' and pbc["legalStatus"] == "פעילה"
    assert category("il-ica-npo", amuta["legalStatus"]) == "active"
    assert category("il-ica-npo", gone["legalStatus"]) == "struck-off"


ICA_HEAD = "number,name_he,name_en,type,status,incorporated,street,house_number,postcode,town,country\n"
ICA = {
    "ilica/manifest.csv": "path,rows,original_file,original_sha256\n",
    "ilica/register/2026-12-20/entities-01.csv": ICA_HEAD
    + "510006513,ישיבת דוגמה בע~מ (חל~צ),,ישראלית חברה פרטית,מחוסלת מרצון,2013-06-03,הרצל,10,6100001,תל אביב,ישראל\n"
    + "512345678,דוגמה בע~מ,EXAMPLE LTD,ישראלית חברה ציבורית,פעילה,1990-03-04,,,,חיפה,ישראל\n"
    + "560000001,חברת חוץ,FOREIGN CO INC,חוץ חברה פרטית,נגרעה מהמרשם,2001-01-01,,,,,ארצות הברית\n"
    + "512000000,סוג אחר,,אגודה,פעילה,,,,,,\n",
}


def test_israel_companies_records():
    from lc_ingest.bulk_batch8 import ISRAEL_COMPANIES

    assert PROFILES["il-ica"] is ISRAEL_COMPANIES and ISRAEL_COMPANIES.file_url == ""
    kept, why = mapped(ISRAEL_COMPANIES, ICA)
    assert [r["registrationNumber"] for r in kept] == ["510006513", "512345678", "560000001"]
    assert why == ["corporation type not reviewed: אגודה"]
    pbc, public, foreign = kept
    # The same corporation number as il-ica-npo's record of it: the same directory ID, so one entity.
    assert pbc["directoryId"] == mint("IL", "IL-ICA", "510006513")
    assert pbc["legalAddress"] == {"addressLines": ["הרצל 10"], "city": "תל אביב", "postalCode": "6100001",
                                   "country": "IL"}
    assert public["otherNames"] == ["EXAMPLE LTD"] and public["legalJurisdiction"] == "IL"
    assert public["incorporationDate"] == "1990-03-04" and pbc["incorporationDate"] == "2013-06-03"
    # A foreign company: no Israeli jurisdiction, and its date is its registration in Israel.
    assert "legalJurisdiction" not in foreign and "incorporationDate" not in foreign
    # With no Israeli address, its country is still kept: without it the record had no place and was anomalous.
    assert foreign["legalAddress"] == {"country": "US"}
    assert {r["legalStatus"]: category("il-ica", r["legalStatus"]) for r in kept} == {
        "מחוסלת מרצון": "dissolved", "פעילה": "active", "נגרעה מהמרשם": "inactive"}


def test_israel_companies_come_before_the_non_profits_list_in_the_registry():
    """A public-benefit company is in both il-ica and il-ica-npo under one corporation number (one directory ID).
    In the snapshot merge the earlier source keeps every field, so il-ica (the Registrar of Companies' own record)
    must come first. The merge itself: packages/lc_publish/tests/test_israel_overlap.py."""
    from lc_core.sources import pipelines

    assert [p["records_as"] for p in pipelines() if p["id"] in ("il-ica", "il-ica-npo")] == ["il-ica", "il-ica-npo"]


def test_israel_companies_read_more_countries_and_never_guess():
    """2026-12-27 trial: 1,239 foreign companies were anomalous (neither a jurisdiction nor a country)."""
    from lc_ingest.bulk_batch8 import il_company_record, il_country
    from datetime import date

    from lc_ingest.repair import Screen

    assert il_country("צרפת") == "FR" and il_country("איי קיימן") == "KY" and il_country("קפריסין") == "CY"
    assert il_country("ישראל") == "IL" and il_country("Cyprus") == "CY"
    assert il_country("ארץ לא ידועה") == "" and il_country("") == ""
    row = {"number": "560000002", "name_he": "חברת חוץ", "type": "חוץ חברה פרטית", "status": "פעילה",
           "country": "צרפת"}
    record = il_company_record(row)
    assert record["legalAddress"] == {"country": "FR"} and not record.get("legalJurisdiction")
    assert Screen(date(2026, 12, 27)).record(record) is not None
    # Nothing says where it is, not even an Israeli street or town: left out (owner, 2026-12-29), never guessed.
    for gap in ({"country": ""}, {"country": "ארץ לא ידועה"}, {"country": "", "street": "הרצל", "town": "תל אביב"}):
        with pytest.raises(Skip, match="foreign company with no readable country"):
            il_company_record({**row, "number": "560000003", **gap})
    israeli = il_company_record({**row, "number": "512345679", "type": "ישראלית חברה פרטית", "country": ""})
    assert israeli["legalJurisdiction"] == "IL"  # an Israeli company without a country is kept


def test_israel_companies_fall_back_to_the_english_name_only_when_the_hebrew_one_is_unusable():
    from lc_ingest.bulk_batch8 import il_company_record

    row = {"number": "512926593", "type": "ישראלית חברה פרטית", "status": "פעילה", "country": "ישראל"}
    dotted = il_company_record({**row, "name_he": ".", "name_en": "EXAMPLE LTD"})
    assert dotted["legalName"] == "EXAMPLE LTD" and dotted["otherNames"] == []
    both = il_company_record({**row, "name_he": "דוגמה בע~מ", "name_en": "EXAMPLE LTD"})
    assert both["legalName"] == "דוגמה בע~מ" and both["otherNames"] == ["EXAMPLE LTD"]
    neither = il_company_record({**row, "name_he": ".", "name_en": "-"})
    assert neither["legalName"] == "."  # left for the screen to mark anomalous, never invented
