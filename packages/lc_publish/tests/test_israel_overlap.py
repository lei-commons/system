"""Israel's public-benefit companies are in both il-ica (the companies database) and il-ica-npo (amutot and
public-benefit companies) under one corporation number: one directory ID, so one entity. The registry lists il-ica
first, so the merged entity keeps the Registrar of Companies' status, type and address, and il-ica-npo only fills
gaps: never two records for one company, never the non-profits list's older status."""

from lc_core.sources import pipelines
from lc_ingest.bulk_batch8 import ISRAEL_COMPANIES, ISRAEL_NPO
from lc_publish.snapshot import merge

COMPANY = {"number": "510006513", "name_he": "ישיבת דוגמה בע~מ (חל~צ)", "name_en": "", "type": "ישראלית חברה פרטית",
           "status": "מחוסלת מרצון", "incorporated": "2013-06-03", "street": "הרצל", "house_number": "10",
           "postcode": "6100001", "town": "תל אביב", "country": "ישראל"}
NPO = {"number": "510006513", "kind": "public-benefit-company", "name_he": "ישיבת דוגמה בע~מ (חל~צ)",
       "name_en": "Example Yeshiva", "registered": "2013-06-03", "status": "פעילה", "status_date": "",
       "street": "", "house_number": "", "postcode": "", "town": "בני ברק"}


def test_a_public_benefit_company_is_one_entity_with_the_companies_register_first():
    order = [p["records_as"] for p in pipelines() if p["id"] in ("il-ica", "il-ica-npo")]
    assert order == ["il-ica", "il-ica-npo"]
    company, npo = ISRAEL_COMPANIES.record(COMPANY), ISRAEL_NPO.record(NPO)  # as the ingest jobs map them
    assert company["directoryId"] == npo["directoryId"]
    merged = merge({"il-ica": {company["directoryId"]: company}, "il-ica-npo": {npo["directoryId"]: npo}},
                   order=order)
    assert list(merged) == [company["directoryId"]]
    one = merged[company["directoryId"]]
    assert one["sources"] == ["il-ica", "il-ica-npo"]
    assert one["legalStatus"] == "מחוסלת מרצון" and one["statusCategory"] == "dissolved"
    assert one["legalForm"] == "ישראלית חברה פרטית" and one["legalAddress"]["city"] == "תל אביב"
    assert one["otherNames"] == ["Example Yeshiva"]  # a gap the non-profits list fills
