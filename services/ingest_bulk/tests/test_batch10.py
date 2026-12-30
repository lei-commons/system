"""Batch 10, on trial: Poland's KRS open API, Germany's OffeneRegister.de snapshot, Northern Ireland's register of
charities (owner-supplied) and the UK's Find a Tender notices. Every input is synthetic, in the sources' layouts."""

import bz2
import io
import json
import tarfile
from datetime import date, datetime

import pytest
import yaml
from lc_core.directory_id import mint
from lc_core.fetch import Denied, FetchError
from lc_core.licence import _sources, records, validate
from lc_core.status import CONFIG, StatusMap, categories, default
from lc_ingest.bulk_batch10 import (FIND_A_TENDER, GERMANY, KRS_BULLETIN, KRS_EXTRACT, NI_CHARITIES, POLAND,
                                    fts_fetch, fts_plan, krs_fetch, krs_plan)
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES
from ingest_bulk.job import find_for


def category(source, word):
    # default() keeps only built sources' words, so a stopped one's (Poland's) are read from the file.
    words = yaml.safe_load((CONFIG / "status.yaml").read_text(encoding="utf-8"))["sources"]
    found, mapped = (StatusMap({source: words[source]}, categories()) if source == "pl-krs"
                     else default()).category(source, word)
    assert mapped, f"{source}: {word!r} is not in config/status.yaml"
    return found


def mapped(profile, rows):
    kept, why = [], []
    for row in rows:
        try:
            kept.append(profile.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


def test_polands_trial_is_stopped():
    # The owner stopped it on 2026-12-28; its reader, licence record and status words stay, still tested here.
    source = next(s for s in _sources() if s["id"] == "pl-krs")
    assert source["status"] == "disabled" and "pipeline" not in source
    licence = validate(source["licence_record"], "pl-krs")
    assert licence["class"] == "provider-terms" and licence["permissions"]["commercial"] and "GDPR" in licence["basis"]


def test_profiles_are_registered_with_licence_records():
    for profile in (POLAND, GERMANY, NI_CHARITIES, FIND_A_TENDER):
        assert PROFILES[profile.source] is profile
    licences = records()
    assert licences["de-offeneregister"]["class"] == "open-attribution"
    assert "2017-2019" in licences["de-offeneregister"]["attribution_text"]
    assert licences["gb-ccni"]["id"] == licences["gb-find-a-tender"]["id"] == "OGL-UK-3.0"


# ---- Poland ----

def extract(number="0000028860", register="RejP", name="PRZYKŁAD SPÓŁKA AKCYJNA", section6=None, earlier=False,
            deleted=None):
    header = {"rejestr": register, "numerKRS": number, "dataRejestracjiWKRS": "19.07.2001"}
    if deleted:
        header["dataWykreslenia"] = deleted
    entity = {"formaPrawna": "SPÓŁKA AKCYJNA", "nazwa": name, "identyfikatory": {"nip": "7740001454"}}
    if earlier:
        entity["daneOWczesniejszejRejestracji"] = {"nazwaPoprzedniegoRejestru": "RHB"}
    return {"odpis": {"rodzaj": "Aktualny", "naglowekA": header, "dane": {
        "dzial1": {"danePodmiotu": entity, "siedzibaIAdres": {
            "siedziba": {"kraj": "POLSKA", "miejscowosc": "PŁOCK"},
            "adres": {"ulica": "CHEMIKÓW", "nrDomu": "7", "miejscowosc": "PŁOCK", "kodPocztowy": "09-411",
                      "kraj": "POLSKA"},
            "adresPocztyElektronicznej": "ZARZAD@EXAMPLE.PL", "adresStronyInternetowej": "WWW.EXAMPLE.PL"}},
        "dzial2": {"reprezentacja": {"sklad": [{"nazwisko": {"nazwiskoICzlon": "KOWALSKI"}, "imiona": {"imie": "JAN"},
                                                 "identyfikator": {"pesel": "5**********"}, "funkcjaWOrganie": "PREZES"}]}},
        "dzial3": {"przedmiotDzialalnosci": {"przedmiotPrzewazajacejDzialalnosci": [
            {"opis": "WYTWARZANIE", "kodDzial": "19", "kodKlasa": "20", "kodPodklasa": "Z"}]}},
        "dzial6": section6 or {}}}}


def test_poland_maps_the_entity_and_never_reads_people_or_the_email():
    record = POLAND.record(extract())
    assert record["directoryId"] == mint("PL", "PL-KRS", "0000028860")
    assert record["legalName"] == "PRZYKŁAD SPÓŁKA AKCYJNA" and record["registrationNumber"] == "0000028860"
    assert record["legalAddress"] == {"addressLines": ["CHEMIKÓW 7"], "city": "PŁOCK", "postalCode": "09-411",
                                      "country": "PL"}
    assert record["website"] == "www.example.pl" and record["industryCodes"] == ["19.20.Z"]
    assert record["incorporationDate"] == "2001-07-19"
    text = json.dumps(record, ensure_ascii=False)
    assert "KOWALSKI" not in text and "ZARZAD" not in text.upper() and "pesel" not in text
    assert category("pl-krs", record["legalStatus"]) == "active"


def test_poland_status_and_dates():
    assert POLAND.record(extract(earlier=True)).get("incorporationDate") is None  # registered before the KRS
    liquidation = POLAND.record(extract(section6={"likwidacja": [{"likwidatorzy": []}]}))["legalStatus"]
    bankrupt = POLAND.record(extract(section6={"postepowanieUpadlosciowe": [{"x": 1}]}))["legalStatus"]
    restructuring = POLAND.record(extract(section6={"postepowanieRestrukturyzacyjne": [{"x": 1}]}))["legalStatus"]
    deleted = POLAND.record(extract(deleted="01.02.2020"))["legalStatus"]
    assert category("pl-krs", liquidation) == category("pl-krs", bankrupt) == "in-liquidation"
    assert category("pl-krs", restructuring) == "active"
    assert category("pl-krs", deleted) == "struck-off"
    assert category("pl-krs", POLAND.record(extract(section6={"likwidacja": {}}))["legalStatus"]) == "active"
    with pytest.raises(Skip):
        POLAND.record(extract(number="28860"))


def test_poland_plan_moves_the_cursor_and_reads_the_bulletins_since_the_last_run():
    manifest = {}
    key, url = krs_plan(None, manifest, date(2026, 12, 22))
    assert key == "krs 1-1500 bulletins 2026-12-21..2026-12-21" and url == "krs:1:1501:2026-12-21"
    assert manifest == {"krsNext": 1501, "krsBulletin": "2026-12-21"}
    key, url = krs_plan(None, manifest, date(2026, 12, 25))  # three days later: the days in between, at most three
    assert key == "krs 1501-3000 bulletins 2026-12-22..2026-12-24"
    manifest["krsNext"] = 1_300_001  # past the top: a new pass
    assert krs_plan(None, manifest, date(2026, 12, 25))[0].startswith("krs 1-1500")


class KrsGateway:
    def __init__(self, registers, bulletin=(), fail=()):
        self.registers, self.bulletin, self.fail, self.asked = registers, list(bulletin), set(fail), []

    def get_json(self, target):
        self.asked.append(target)
        if "Biuletyn" in target:
            return [str(n) for n in self.bulletin]
        number, register = int(target.split("OdpisAktualny/")[1][:10]), target.split("rejestr=")[1][0]
        if number in self.fail:
            raise FetchError(f"{target} answered 500", 500)
        if self.registers.get(number) != register:
            raise FetchError(f"{target} answered 404", 404)
        return extract(number=f"{number:010d}", register="Rej" + register)


def test_poland_fetch_asks_p_then_s_and_writes_what_it_finds(capsys):
    gateway = KrsGateway({1: "P", 2: "S", 7: "P"}, bulletin=[7, 7, 1])
    out = io.BytesIO()
    krs_fetch(gateway, "krs:1:4:2026-12-21", out, clock=iter(range(100)).__next__)
    lines = [json.loads(x) for x in out.getvalue().splitlines() if x.strip()]
    assert sorted(x["odpis"]["naglowekA"]["numerKRS"] for x in lines) == ["0000000001", "0000000002", "0000000007"]
    assert gateway.asked[0] == KRS_BULLETIN.format(day="2026-12-21")
    assert KRS_EXTRACT.format(number=2, register="P") in gateway.asked
    assert KRS_EXTRACT.format(number=2, register="S") in gateway.asked
    assert KRS_EXTRACT.format(number=1, register="S") not in gateway.asked  # found in P
    event = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert event["event"] == "krs-sample" and event["count"] == 4 and event["records"] == 3 and event["total"] == 7
    assert "missing 1" in event["reason"]
    records = [POLAND.record(x) for x in POLAND.read(io.BytesIO(out.getvalue()))]
    assert len(records) == 3


def test_poland_fetch_says_why_each_number_was_missing(capsys):
    """A number not found is counted by how each register answered (404, 400, or an answer that isn't an extract),
    and a bulletin number not found is counted apart: the bulletin lists numbers that exist (the 2026-12-25 trial
    found 111 of 147 numbers "missing" and the events couldn't say why)."""
    class Odd(KrsGateway):
        def get_json(self, target):
            if "OdpisAktualny/0000000003" in target:
                self.asked.append(target)
                return {"komunikat": "not an extract"}  # a 200 whose shape isn't an extract
            if "OdpisAktualny/0000000002?rejestr=S" in target:
                self.asked.append(target)
                raise FetchError(f"{target} answered 400", 400)
            return super().get_json(target)

    gateway = Odd({1: "P"}, bulletin=[9])
    krs_fetch(gateway, "krs:1:4:2026-12-21", io.BytesIO(), clock=iter(range(100)).__next__)
    event = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert event["missingWhy"] == {"P 404": 2, "S 400": 1, "S 404": 1, "P no extract": 1, "S no extract": 1}
    assert "missing 3" in event["reason"] and "(asked 1, missing 1)" in event["reason"]
    assert "missing why: P 404 2, P no extract 1, S 400 1, S 404 1, S no extract 1" in event["reason"]
    assert "failed: none" in event["reason"]


def test_poland_fetch_fails_only_when_many_answers_fail():
    out = io.BytesIO()
    krs_fetch(KrsGateway({1: "P"}, fail={2}), "krs:1:4:", out)  # one failure in three: counted, the run goes on
    with pytest.raises(FetchError):
        krs_fetch(KrsGateway({}, fail=set(range(1, 40))), "krs:1:40:", io.BytesIO())

    class Refused(KrsGateway):
        def get_json(self, target):
            raise Denied(403, "not-allowed", "host not on the allow-list")
    with pytest.raises(Denied):
        krs_fetch(Refused({}), "krs:1:3:", io.BytesIO())


def test_poland_counts_the_registers_timeouts_and_skips_a_bulletin_that_times_out(capsys):
    class Slow(KrsGateway):  # the gateway answers 502 upstream-error when the register doesn't answer in time
        def get_json(self, target):
            if "Biuletyn" in target or "/0000000002?" in target:
                self.asked.append(target)
                raise Denied(502, "upstream-error", "TimeoutError")
            return super().get_json(target)
    out = io.BytesIO()
    krs_fetch(Slow({1: "P", 3: "S"}), "krs:1:4:2026-12-21", out, clock=iter(range(100)).__next__)
    assert len([x for x in out.getvalue().splitlines() if x.strip()]) == 2
    event = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert event["event"] == "krs-sample" and event["statuses"] == {"TimeoutError": 2}
    assert "errors 1" in event["reason"] and "bulletins failed 1" in event["reason"]
    with pytest.raises(FetchError):  # timeouts on every number still fail the run
        krs_fetch(_AllSlow({}), "krs:1:40:", io.BytesIO())


class _AllSlow(KrsGateway):
    def get_json(self, target):
        raise Denied(502, "upstream-error", "TimeoutError")


def test_poland_find_uses_the_plan_and_names_the_code_on_trial():
    manifest = {"processed": []}
    key, url, filename = find_for(POLAND, date(2026, 12, 22), code="abc123")(None, manifest)
    assert key == "krs 1-1500 bulletins 2026-12-21..2026-12-21 @abc123" and url.startswith("krs:1:1501:")
    assert manifest["krsNext"] == 1501 and filename.endswith(".jsonl")


# ---- Germany ----

def de_row(number="K1101R_HRB150148", register="HRB", name="Beispiel GmbH", status="currently registered", **extra):
    row = {"all_attributes": {"_registerArt": register, "_registerNummer": "150148",
                              "native_company_number": f"Hamburg {register} 150148", "registered_office": "Hamburg",
                              "registrar": "Hamburg", "federal_state": "Hamburg"},
           "company_number": number, "current_status": status, "jurisdiction_code": "de", "name": name,
           "officers": [{"name": "Erika Mustermann", "position": "Geschäftsführer", "start_date": "2018-02-06",
                         "type": "person", "other_attributes": {"city": "Hamburg", "firstname": "Erika",
                                                                "lastname": "Mustermann"}}],
           "registered_address": "Musterstraße 1, 22769 Hamburg.", "retrieved_at": "2018-11-09T18:03:03Z"}
    row.update(extra)
    return row


def test_germanys_numbers_match_its_declared_schemes():
    # docs/source-trials.md item 6: the court's name comes first, so shapes vary by court (config/sources.yaml
    # number_schemes); a number without the register's shape still matches none.
    import re

    from lc_core.sources import number_schemes

    schemes = {name: re.compile(p) for name, p in number_schemes("de-offeneregister").items()}

    def native(value, register="HRB", name="Beispiel GmbH"):
        row = de_row(register=register, name=name)
        row["all_attributes"]["native_company_number"] = value
        return row

    rows = [de_row(), de_row("K1101R_VR5", "VR", "Sportverein Muster e.V."),
            native("Berlin (Charlottenburg) HRB 12345 B"), native("Fürth HRB 1234"),
            native("Frankfurt am Main GnR 77", "GnR", "Muster eG"), native("Bremen HRB 31415 HB"),
            native("")]  # no native number: OffeneRegister's own company number
    kept, _ = mapped(GERMANY, rows)
    found = {r["registrationNumber"]: [n for n, p in schemes.items() if p.fullmatch(r["registrationNumber"])] for r in kept}
    assert found == {"Hamburg HRB 150148": ["court register number"], "Hamburg VR 150148": ["court register number"],
                     "Berlin (Charlottenburg) HRB 12345 B": ["court register number"],
                     "Fürth HRB 1234": ["court register number"], "Frankfurt am Main GnR 77": ["court register number"],
                     "Bremen HRB 31415 HB": ["court register number"],
                     "K1101R_HRB150148": ["OffeneRegister company number"]}
    for wrong in ("Beispiel GmbH", "Musterstraße 1, 22769 Hamburg.", "HRB 150148", "Hamburg PR 12", "150148"):
        assert not any(p.fullmatch(wrong) for p in schemes.values()), wrong


def test_germany_keeps_companies_associations_and_corporate_partnerships_only():
    rows = [de_row(),
            de_row("K1101R_HRA1", "HRA", "Muster Verwaltungs GmbH & Co. KG"),
            de_row("K1101R_HRA2", "HRA", "Hans Muster e.K."),
            de_row("K1101R_HRA3", "HRA", "Muster & Partner OHG"),
            de_row("K1101R_PR4", "PR", "Muster Rechtsanwälte PartG mbB"),
            de_row("K1101R_VR5", "VR", "Sportverein Muster e.V.", status="removed"),
            de_row("K1101R_GnR6", "GnR", "Muster eG", previous_names=[{"company_name": "Alte Muster eG"}]),
            de_row("", "HRB", "Ohne Nummer GmbH")]
    kept, why = mapped(GERMANY, rows)
    assert [r["legalName"] for r in kept] == ["Beispiel GmbH", "Muster Verwaltungs GmbH & Co. KG",
                                              "Sportverein Muster e.V.", "Muster eG"]
    assert why == ["sole trader or partnership of people (HRA)"] * 2 + ["professional partnership (PR)",
                                                                       "no number or name"]
    first = kept[0]
    assert first["directoryId"] == mint("DE", "DE-HR", "K1101R_HRB150148")
    assert first["registrationNumber"] == "Hamburg HRB 150148"
    assert first["legalForm"] == "Gesellschaft mit beschränkter Haftung"
    assert first["legalAddress"] == {"addressLines": ["Musterstraße 1"], "city": "Hamburg", "postalCode": "22769",
                                     "country": "DE"}
    assert first["labels"] == ["as-of:2018-11-09"]
    assert "Mustermann" not in json.dumps(kept, ensure_ascii=False)
    assert kept[1]["legalForm"] == "Kommanditgesellschaft (& Co. KG)"
    assert kept[2]["legalForm"] == "Eingetragener Verein" and category("de-offeneregister", "removed") == "struck-off"
    assert kept[3]["otherNames"] == ["Alte Muster eG"]
    assert category("de-offeneregister", "currently registered") == "active"


def test_germany_reads_the_compressed_lines_and_has_one_fixed_key():
    data = bz2.compress(("\n".join(json.dumps(r) for r in (de_row(), de_row("X2_HRB2"))) + "\n").encode("utf-8"))
    assert len(list(GERMANY.read(io.BytesIO(data)))) == 2
    find = find_for(GERMANY, date(2026, 12, 22))
    assert find(None, {})[0] == find_for(GERMANY, date(2027, 6, 1))(None, {})[0] == "snapshot 2017-2019"


# ---- Northern Ireland charities ----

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


def test_ni_charities_maps_the_cleaned_snapshot():
    head = "number,name,other_name,registered,status,governing_document,website\n"
    files = {"ccni/manifest.csv": "path,rows,original_file,original_sha256\n",
             "ccni/register/2026-12-22/entities-01.csv": head
             + "100002,Cancer Lifeline,,2013-12-13,Registered,Memorandum and Articles,www.example.org\n"
             + "100003,Old Trust,Former Name,2014-01-01,Removed,Will,\n"
             + "100004,Unknown Rules,,2014-01-01,Registered,,\n"
             + "12,Bad Number,,,Registered,,\n"}
    kept, why = mapped(NI_CHARITIES, NI_CHARITIES.read(bundle(files)))
    assert [r["registrationNumber"] for r in kept] == ["100002", "100003", "100004"] and why == ["no charity number or name"]
    assert kept[0]["directoryId"] == mint("GB", "GB-CCNI", "100002")
    assert kept[0]["legalForm"] == "Charitable company" and kept[1]["legalForm"] == "Charitable trust"
    assert kept[2]["legalForm"] == "Charity" and kept[1]["otherNames"] == ["Former Name"]
    assert "legalAddress" not in kept[0]
    assert category("gb-ccni", "Registered") == "active" and category("gb-ccni", "Removed") == "inactive"


# ---- Find a Tender ----

def party(name, roles, identifier=None, extra=(), **more):
    p = {"name": name, "roles": roles, "id": f"party-{name}",
         "address": {"streetAddress": "1 High St", "locality": "Cambridge", "postalCode": "CB1 1AA", "country": "GB"},
         "contactPoint": {"email": "someone@example.gov.uk", "name": "A Person"},
         "control": [{"name": "A Person"}],
         "details": {"url": "https://example.gov.uk", "classifications": [
             {"scheme": "UK_CA_TYPE", "id": "x", "description": "Public authority - central government"}]}}
    if identifier:
        p["identifier"] = {"scheme": identifier[0], "id": identifier[1]}
    p["additionalIdentifiers"] = [{"scheme": s, "id": i} for s, i in extra]
    p.update(more)
    return p


def releases(*parties_lists):
    return b"\n" + b"".join(json.dumps({"ocid": f"ocds-{i}", "parties": ps}).encode() + b"\n"
                            for i, ps in enumerate(parties_lists))


def test_find_a_tender_keeps_public_bodies_and_registered_suppliers_once():
    data = releases(
        [party("Cambridge Hospitals NHS Trust", ["buyer"], ("GB-NHS", "RGT"), [("GB-PPON", "PPCP-1111-AAAA")]),
         party("SGS United Kingdom Limited", ["supplier"], ("GB-COH", "01193985"), [("GB-PPON", "PLYM-2222-BBBB")]),
         party("Jo Bloggs Plumbing", ["supplier"], ("GB-PPON", "PQRS-3333-CCCC")),
         party("A Charity", ["tenderer"], ("GB-CHC", "123456")),
         party("Unnamed Court", ["reviewBody"])],
        [party("Cambridge Hospitals NHS Trust", ["procuringEntity"], ("GB-PPON", "PPCP-1111-AAAA")),
         party("Some University", ["supplier"], ("GB-UKPRN", "10007788")),
         party("Ville de Paris", ["buyer"], ("FR-RCS", "123"))])
    kept, why = mapped(FIND_A_TENDER, FIND_A_TENDER.read(io.BytesIO(data)))
    names = [r["legalName"] for r in kept]
    assert names == ["Cambridge Hospitals NHS Trust", "Some University"]
    nhs = kept[0]
    assert nhs["directoryId"] == mint("GB", "GB-PPON", "PPCP-1111-AAAA") and nhs["registrationAuthority"] == "GB-PPON"
    assert nhs["legalForm"] == "Public authority - central government" and nhs["website"] == "https://example.gov.uk"
    assert kept[1]["directoryId"] == mint("GB", "GB-UKPRN", "10007788")
    assert category("gb-find-a-tender", nhs["legalStatus"]) == "unknown"
    text = json.dumps(kept)
    assert "someone@" not in text and "A Person" not in text
    assert sorted(why) == sorted(["already in the directory through its register (Companies House or a charity register)"] * 2
                                 + ["supplier with no register identifier (it may be a sole trader)",
                                    "no organisation identifier", "identifier from another country's register"])


def test_find_a_tender_takes_a_usable_name_from_another_notice_of_the_party():
    # The 2026-12-30 trial: one buyer's newest notice named it "1", an anomalous record. The same identifier in an
    # older notice carries its real name. A usable newest name is never replaced, and a placeholder never wins.
    ppon = ("GB-PPON", "PQGC-5667-VDDT")
    data = releases([party("1", ["buyer"], ppon)], [party("-", ["buyer"], ppon)],
                    [party("Parish Council of Somewhere", ["buyer"], ppon)], [party("Another Name", ["buyer"], ppon)],
                    [party("Borough Council", ["buyer"], ("GB-PPON", "PAAA-1111-BBBB"))],
                    [party("1", ["buyer"], ("GB-PPON", "PAAA-1111-BBBB"))],
                    [party("2", ["buyer"], ("GB-PPON", "PCCC-2222-DDDD"))])
    kept, _ = mapped(FIND_A_TENDER, FIND_A_TENDER.read(io.BytesIO(data)))
    assert [r["legalName"] for r in kept] == ["Parish Council of Somewhere", "Borough Council", "2"]


def test_find_a_tender_plan_reads_new_notices_and_walks_back():
    manifest = {}
    key, url = fts_plan(None, manifest, date(2026, 12, 22), now=datetime(2026, 12, 22, 8, 0, 0))
    assert url == "fts:2026-12-21T08:00:00,2026-12-22T08:00:00|2026-12-14T08:00:00,2026-12-21T08:00:00"
    assert manifest == {"ftsSince": "2026-12-22T08:00:00", "ftsBackTo": "2026-12-14T08:00:00"}
    key, url = fts_plan(None, manifest, date(2026, 12, 23), now=datetime(2026, 12, 23, 8, 0, 0))
    assert url == "fts:2026-12-22T08:00:00,2026-12-23T08:00:00|2026-12-07T08:00:00,2026-12-14T08:00:00"
    manifest["ftsBackTo"] = "2021-01-01T00:00:00"  # the walk back is done: only new notices
    assert "|" not in fts_plan(None, manifest, date(2026, 12, 24), now=datetime(2026, 12, 24, 8))[1]


def test_find_a_tender_fetch_follows_the_pages(capsys):
    class Pages:
        def __init__(self):
            self.asked = []

        def get_json(self, target):
            self.asked.append(target)
            if "cursor=2" in target:
                return {"releases": [{"ocid": "b"}], "links": {}}
            return {"releases": [{"ocid": "a"}], "links": {"next": target + "&cursor=2"}}
    gateway, out = Pages(), io.BytesIO()
    fts_fetch(gateway, "fts:2026-12-21T08:00:00,2026-12-22T08:00:00", out)
    assert [json.loads(x)["ocid"] for x in out.getvalue().splitlines() if x.strip()] == ["a", "b"]
    assert "updatedFrom=2026-12-21T08:00:00&updatedTo=2026-12-22T08:00:00" in gateway.asked[0]
    event = json.loads(capsys.readouterr().out.strip())
    assert event == {"event": "fts-read", "source": "gb-find-a-tender", "count": 2, "parts": 2}


def test_poland_fetch_reports_progress_and_the_failed_answers_statuses(capsys, monkeypatch):
    monkeypatch.setattr("lc_ingest.bulk_batch10._settings", lambda source: {"progress_every": 2})
    krs_fetch(KrsGateway({1: "P", 3: "S"}, fail={2}), "krs:1:5:", io.BytesIO(), clock=iter(range(100)).__next__)
    events = [json.loads(x) for x in capsys.readouterr().out.strip().splitlines()]
    assert [e["event"] for e in events] == ["krs-progress", "krs-progress", "krs-sample"]
    assert events[0]["count"] == 2 and events[0]["statuses"] == {"500": 1} and events[-1]["records"] == 2


def test_poland_fetch_stops_after_failures_in_a_row_and_says_so(capsys):
    fail = set(range(5, 40))  # the first four answer, then every one fails: stopped at ten in a row, not at the share
    with pytest.raises(FetchError, match="10 in a row"):
        krs_fetch(KrsGateway({1: "P"}, fail=fail), "krs:1:200:", io.BytesIO())
    event = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert event["event"] == "krs-failed" and event["count"] == 14 and event["statuses"] == {"500": 10}


def test_poland_fetch_keeps_what_it_has_when_its_time_is_up(capsys, monkeypatch):
    """Below the job's own limit, which would lose the whole slice and repeat it the next day."""
    monkeypatch.setattr("lc_ingest.bulk_batch10._settings", lambda source: {"minutes": 1})
    ticks = iter([0, 0, 20, 40, 61, 61, 61])  # 20 s a number: three asked, then the minute is up
    out = io.BytesIO()
    krs_fetch(KrsGateway({1: "P", 2: "P", 3: "P"}), "krs:1:10:", out, clock=ticks.__next__)
    assert len([x for x in out.getvalue().splitlines() if x.strip()]) == 3
    event = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert event["stoppedBy"] == "minutes" and event["count"] == 3 and event["notReached"] == 6
