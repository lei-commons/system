"""Batch 13, on trial: Romania's ONRC open data, Slovakia's RPO snapshot and Virginia's SCC datasets.
Every input is synthetic, in the layouts the publishers are expected to use (none was read while building)."""

import gzip
import io
import json
import zipfile
from datetime import date

import pytest
from lc_core.directory_id import mint
from lc_core.fetch import FetchError
from lc_ingest import bulk_batch13
from lc_ingest.bulk_batch13 import (RO_SEARCH, ROMANIA, SLOVAKIA, VA_PACKAGE, VIRGINIA, json_entities, ro_fetch,
                                    ro_locate, ro_number, sk_fetch, sk_locate, va_fetch, va_locate)
from lc_ingest.gleif import Skip
from ingest_bulk.job import find_for


def mapped(profile, rows):
    kept, why = [], []
    for row in rows:
        try:
            kept.append(profile.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


class Gateway:
    """Answers by URL: JSON for get_json, bytes (or an exception) for download."""

    def __init__(self, json_answers=None, files=None):
        self.json_answers, self.files, self.asked = json_answers or {}, files or {}, []

    def get_json(self, url):
        self.asked.append(url)
        return self.json_answers[url]

    def download(self, url, out):
        self.asked.append(url)
        found = self.files[url]
        if isinstance(found, Exception):
            raise found
        out.write(found)
        return len(found)


def events(capsys, name):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()
            if line.startswith("{") and json.loads(line).get("event") == name]


def test_profiles_are_built_as_bulk_trial_profiles():
    assert [p.source for p in bulk_batch13.BATCH13] == ["ro-onrc", "sk-rpo", "us-va-scc"]
    assert [p.job for p in bulk_batch13.BATCH13] == ["ingest-ro", "ingest-sk", "ingest-va"]
    assert all(p.guard_names and p.locate for p in bulk_batch13.BATCH13)


def test_profiles_are_registered_with_licence_records_and_status_words():
    from lc_core.licence import records
    from lc_core.sources import stage
    from lc_core.status import default
    from lc_ingest.profiles import PROFILES

    for profile in bulk_batch13.BATCH13:
        promoted = profile.source == "sk-rpo"  # 2026-12-30
        assert PROFILES[profile.source] is profile
        assert stage(profile.source) == ("production" if promoted else "trial")
    licences = records()
    assert licences["ro-onrc"]["id"] == licences["sk-rpo"]["id"] == "CC-BY-4.0"
    assert licences["us-va-scc"]["class"] == "provider-terms" and not licences["us-va-scc"]["stated"]
    statuses = default()
    for source, word, category in (("ro-onrc", "funcțiune", "active"), ("ro-onrc", "radiată", "struck-off"),
                                   ("sk-rpo", bulk_batch13.SK_ACTIVE, "active"),
                                   ("sk-rpo", bulk_batch13.SK_ENDED, "dissolved"),
                                   ("us-va-scc", "ACTIVE", "active"), ("us-va-scc", "MERGED", "merged")):
        assert statuses.category(source, word) == (category, True)


# ---- Romania ----

RO_FILES = "https://data.gov.ro/dataset/firme-2026-12/resource/{}/download/{}"


def ro_package(day, name="firme-2026-12", created="2026-12-02T08:00:00"):
    return {"name": name, "title": f"Firme înregistrate la Registrul Comerțului până la data de {day}",
            "metadata_created": created,
            "resources": [{"name": n, "url": ("http://" if n == "n_stare_firma.csv" else "https://")
                           + RO_FILES.format(i, n)[len("https://"):]}
                          for i, n in enumerate(("od_firme.csv", "od_reprezentanti_legali.csv", "od_stare_firma.csv",
                                                 "n_stare_firma.csv", "od_caen_autorizat.csv"))]}


def test_romania_locates_the_newest_snapshot_by_its_title_and_never_the_representatives_file():
    answer = {"result": {"results": [
        {"title": "Alt set de date", "name": "other"},
        ro_package("01.12.2026"),
        ro_package("01.09.2026", name="firme-2026-09", created="2026-12-05T00:00:00"),  # touched later, older data
    ]}}
    key, url = ro_locate(Gateway({RO_SEARCH: answer}))
    assert key == "2026-12-01"
    parts = url.split("|")
    assert parts[0] == "ro-onrc" and [p.rsplit("/", 1)[-1] for p in parts[1:]] == [
        "od_firme.csv", "od_stare_firma.csv", "n_stare_firma.csv"]
    assert all(p.startswith("https://data.gov.ro/") for p in parts[1:])  # http upgraded
    assert "reprezentanti" not in url


def test_romania_locate_fails_with_the_files_it_found(capsys):
    package = ro_package("01.12.2026")
    package["resources"] = [r for r in package["resources"] if "stare" not in r["name"]]
    with pytest.raises(ValueError, match="od_reprezentanti_legali") as err:
        ro_locate(Gateway({RO_SEARCH: {"result": {"results": [package]}}}))
    assert "od_stare_firma" in str(err.value)
    assert events(capsys, "layout-unexpected")[0]["source"] == "ro-onrc"
    with pytest.raises(ValueError, match="result.results|help|success"):
        ro_locate(Gateway({RO_SEARCH: {"success": True, "help": "x"}}))


FIRMS = (
    "DENUMIRE^CUI^COD_INMATRICULARE^DATA_INMATRICULARE^EUID^FORMA_JURIDICA^ADR_TARA^ADR_LOCALITATE^ADR_JUDET^"
    "ADR_DEN_STRADA^ADR_NR_STRADA^ADR_BLOC^ADR_SCARA^ADR_ETAJ^ADR_APARTAMENT^ADR_COD_POSTAL^ADR_SECTOR^ADR_COMPLETARE\n"
    "EXEMPLU COMERT SRL^123456^J40/01234/2005^15.03.2005^ROONRC.J40/1234/2005^SRL^România^Bucureşti^Bucureşti^"
    "Strada Exemplu^10^A1^2^3^45^010101^1^lângă parc\n"
    "POPESCU ION PERSOANA FIZICA AUTORIZATA^223456^F12/555/2010^01.02.2010^^PFA^România^Cluj-Napoca^Cluj^"
    "Strada Privata^7^^^^^400001^^\n"
    "IONESCU MARIA INTREPRINDERE INDIVIDUALA^323456^F05/9/2012^01.02.2012^^ÎNTREPRINDERE INDIVIDUALĂ^România^Oradea^"
    "Bihor^Strada Casei^1^^^^^410001^^\n"
    "COOPERATIVA EXEMPLU^423456^C22/3/1995^1995-06-01^^COOPERATIVA^România^Iaşi^Iaşi^^^^^^^^^\n"
    "FARA STARE SA^523456^J35/77/2001^01.01.2001^^SA^România^Timişoara^Timiş^Bulevardul Mare^2^^^^^300001^^\n"
).encode("utf-8") + "CAFÉ VECHI SRL^623456^J12/8/2019^01.01.2019^^SRL^^Cluj^Cluj^^^^^^^^^\n".encode("cp1252")
STATES = b"COD_INMATRICULARE^COD\nJ40/1234/2005^1048\nJ40/1234/2005^1060\nF12/555/2010^1048\nC22/3/1995^1050\n" \
         b"J12/8/2019^9999\n"
NAMES = "COD^DENUMIRE\n1048^funcțiune\n1050^radiată\n1060^în insolvență\n".encode("utf-8")
RO_URL = "|".join(["ro-onrc", "https://data.gov.ro/f/od_firme.csv", "https://data.gov.ro/f/od_stare_firma.csv",
                   "https://data.gov.ro/f/n_stare_firma.csv"])


def ro_gateway(firms=FIRMS, states=STATES, names=NAMES):
    return Gateway(files={"https://data.gov.ro/f/od_firme.csv": firms, "https://data.gov.ro/f/od_stare_firma.csv": states,
                          "https://data.gov.ro/f/n_stare_firma.csv": names})


def test_romania_fetch_joins_the_statuses_and_drops_natural_persons_before_writing(capsys):
    out = io.BytesIO()
    assert ro_fetch(ro_gateway(), RO_URL, out) == len(out.getvalue())
    text = out.getvalue().decode("utf-8")
    assert "POPESCU" not in text and "IONESCU" not in text and "Privata" not in text  # never written
    assert "lângă parc" not in text and "45" not in json.dumps([json.loads(x).get("building") for x in
                                                                 text.splitlines() if x])
    rows = list(ROMANIA.read(io.BytesIO(out.getvalue())))
    assert [r["number"] for r in rows] == ["J40/1234/2005", "C22/3/1995", "J35/77/2001", "J12/8/2019"]
    read = events(capsys, "ro-read")[0]
    assert read["firms"] == 6 and read["natural_persons_dropped"] == 2 and read["written"] == 4
    assert read["without_a_status"] == 1 and read["status_codes_without_a_name"] == 1
    assert read["dropped_forms"] == {"PFA": 1, "ÎNTREPRINDERE INDIVIDUALĂ": 1}

    kept, why = mapped(ROMANIA, rows)
    assert why == []
    srl, coop, sa, cafe = kept
    assert srl["directoryId"] == mint("RO", "RO-ONRC", "J40/1234/2005") and srl["registrationNumber"] == "J40/1234/2005"
    assert srl["legalName"] == "EXEMPLU COMERT SRL" and srl["legalForm"] == "SRL" and srl["legalJurisdiction"] == "RO"
    assert srl["legalStatus"] == "funcțiune; în insolvență" and coop["legalStatus"] == "radiată"
    assert "legalStatus" not in sa and cafe["legalStatus"] == "9999"  # a code without a name stays a code
    assert srl["incorporationDate"] == "2005-03-15" and coop["incorporationDate"] == "1995-06-01"
    # the street, number and building; never the staircase, floor or flat
    assert srl["legalAddress"] == {"addressLines": ["Strada Exemplu 10, Bl. A1"], "city": "Bucureşti, Sector 1",
                                   "region": "Bucureşti", "postalCode": "010101", "country": "RO"}
    assert cafe["legalName"] == "CAFÉ VECHI SRL"  # a cp1252 line among UTF-8 ones


def test_romania_drops_a_natural_person_in_the_mapper_too():
    with pytest.raises(Skip, match="natural person"):
        ROMANIA.mapper({"name": "X", "number": "F12/1/2010", "form": "SRL"})
    with pytest.raises(Skip, match="natural person"):
        ROMANIA.mapper({"name": "X", "number": "J12/1/2010", "form": "Persoană fizică autorizată"})
    with pytest.raises(Skip, match="isn't a legal person"):
        ROMANIA.mapper({"name": "X", "number": "12345", "form": "SRL"})
    assert ro_number("J 40/01234/2005") == "J40/1234/2005" and ro_number("J2005001234408") == "J2005001234408"


def test_romania_fails_loudly_with_the_header_names_never_values(capsys):
    firms = "NUME^CUI^NR\nPOPESCU ION^1^F1/1/2001\n".encode()
    with pytest.raises(ValueError, match=r"OD_FIRME has \['NUME', 'CUI', 'NR'\], and no column for \['name'"):
        ro_fetch(ro_gateway(firms=firms), RO_URL, io.BytesIO())
    assert events(capsys, "layout-unexpected")[0]["found"] == ["NUME", "CUI", "NR"]
    # a file without a header: its first line (which may hold a person's name) is described, not shown
    states = b"J40/1234/2005^1048\n"
    with pytest.raises(ValueError, match="looks like data") as err:
        ro_fetch(ro_gateway(states=states), RO_URL, io.BytesIO())
    assert "1048" not in str(err.value) and "J40" not in str(err.value)


def test_romania_find_names_the_code_on_trial():
    gateway = Gateway({RO_SEARCH: {"result": {"results": [ro_package("01.12.2026")]}}})
    key, url, filename = find_for(ROMANIA, date(2026, 12, 27), code="abc123")(gateway, {})
    assert key == "2026-12-01 @abc123" and url.startswith("ro-onrc|") and filename == "ro-onrc-2026-12-01.jsonl"


# ---- Slovakia ----

SK_BASE = "https://frkqbrydxwdp.compat.objectstorage.eu-frankfurt-1.oraclecloud.com/susr-rpo"


def listing(keys, token=None):
    contents = "".join(f"<Contents><Key>{k}</Key><Size>10</Size></Contents>" for k in keys)
    more = f"<IsTruncated>true</IsTruncated><NextContinuationToken>{token}</NextContinuationToken>" if token else \
        "<IsTruncated>false</IsTruncated>"
    return (f'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<Name>susr-rpo</Name><Prefix>batch-init/</Prefix>{contents}{more}</ListBucketResult>").encode()


def test_slovakia_locates_the_newest_snapshot_set_from_the_listing_page_after_page():
    first = f"{SK_BASE}?list-type=2&prefix=batch-init%2F"
    second = f"{SK_BASE}?list-type=2&prefix=batch-init%2F&continuation-token=abc"
    gateway = Gateway(files={
        first: listing(["batch-init/init_2026-11-01_001.json.gz", "batch-init/init_2026-12-01_002.json.gz"], "abc"),
        second: listing(["batch-init/init_2026-12-01_001.json.gz", "batch-init/readme.txt"])})
    key, url = sk_locate(gateway)
    assert key == "init 2026-12-01 (2 parts)"
    assert url.split("|") == ["sk-rpo", f"{SK_BASE}/batch-init/init_2026-12-01_001.json.gz",
                              f"{SK_BASE}/batch-init/init_2026-12-01_002.json.gz"]


def test_slovakia_listing_failures_are_clear(capsys):
    first = f"{SK_BASE}?list-type=2&prefix=batch-init%2F"
    with pytest.raises(FetchError, match="bucket's name is an assumption") as err:
        sk_locate(Gateway(files={first: FetchError("answered 404", 404)}))
    assert err.value.status == 404
    with pytest.raises(ValueError, match="isn't an S3 XML listing"):
        sk_locate(Gateway(files={first: b"<html>nope"}))
    with pytest.raises(ValueError, match="readme.txt"):
        sk_locate(Gateway(files={first: listing(["batch-init/readme.txt"])}))


def sk_entity(ico="12345678", name="Príklad s.r.o.", code="112", form="Spoločnosť s ručením obmedzeným",
              terminated=None):
    entity = {
        "id": 1,
        "identifiers": [{"value": ico, "validFrom": "2001-01-01"}],
        "fullNames": [{"value": "Starý názov s.r.o.", "validFrom": "2001-01-01", "validTo": "2010-01-01"},
                      {"value": name, "validFrom": "2010-01-02"}],
        "addresses": [{"street": "Hlavná", "regNumber": 1234, "buildingNumber": "5", "postalCodes": ["811 01"],
                       "municipality": {"value": "Bratislava", "code": "SK0102528595"},
                       "country": {"value": "Slovenská republika", "code": "703"}, "validFrom": "2010-01-02"}],
        "legalForms": [{"value": {"code": code, "value": form}, "validFrom": "2001-01-01"}],
        "establishment": "2001-01-01",
        "statutoryBodies": [{"personName": {"formatedName": "Ján Konateľ"}, "address": {"street": "Súkromná"}}],
        "stakeholders": [{"personName": {"formatedName": "Eva Spoločníčka"}}],
    }
    if terminated:
        entity["termination"] = terminated
    return entity


PERSON = sk_entity("87654321", "Ján Živnostník", "101", "Podnikateľ-fyzická osoba-nezapísaný v obchodnom registri")


def gz(text: str) -> bytes:
    return gzip.compress(text.encode("utf-8"))


def test_slovakia_fetch_streams_each_part_and_never_writes_people(capsys):
    parts = [f"{SK_BASE}/batch-init/init_2026-12-01_00{n}.json.gz" for n in (1, 2, 3)]
    gateway = Gateway(files={
        parts[0]: gz(json.dumps([sk_entity(), PERSON])),                                   # an array
        parts[1]: gz(json.dumps({"count": 2, "results": [sk_entity("1234567", "Nadácia Príklad", "117", "Nadácia"),
                                                          sk_entity("00654321", "Iná", "", "")]})),  # a wrapper
        parts[2]: gz("\n".join(json.dumps(e) for e in (
            sk_entity("11112222", "Zaniknutá a.s.", "121", "Akciová spoločnosť", terminated="2020-05-31"),
            sk_entity("22223333", "Pobočka", "931", "Organizačná zložka podniku zahraničnej osoby"),
            sk_entity("33334444", "Neznáma", "999", "Ostatné"))))})                       # JSON lines
    out = io.BytesIO()
    sk_fetch(gateway, "|".join(["sk-rpo", *parts]), out)
    text = out.getvalue().decode("utf-8")
    assert "Konateľ" not in text and "Spoločníčka" not in text and "Súkromná" not in text and "Živnostník" not in text
    read = events(capsys, "sk-read")[0]
    assert read["parts"] == 3 and read["entities"] == 7 and read["written"] == 5
    assert read["natural_persons_dropped"] == 1 and read["no_legal_form_dropped"] == 1
    assert "statutoryBodies" in read["reason"] and "stakeholders" in read["reason"]

    kept, why = mapped(SLOVAKIA, list(SLOVAKIA.read(io.BytesIO(out.getvalue()))))
    assert why == ["legal form not reviewed: 999"]
    sro, foundation, ended, branch = kept
    assert sro["directoryId"] == mint("SK", "SK-RPO", "12345678") and sro["registrationNumber"] == "12345678"
    assert sro["legalName"] == "Príklad s.r.o." and sro["legalForm"] == "Spoločnosť s ručením obmedzeným"
    assert sro["legalStatus"] == "Registrovaný" and sro["incorporationDate"] == "2001-01-01"
    assert sro["legalAddress"] == {"addressLines": ["Hlavná 1234/5"], "city": "Bratislava", "postalCode": "81101",
                                   "country": "SK"}
    assert foundation["registrationNumber"] == "01234567"  # an IČO written without its leading zero
    assert ended["legalStatus"] == "Zaniknutý" and ended["dissolutionDate"] == "2020-05-31"
    assert "legalJurisdiction" not in branch and "incorporationDate" not in branch


def test_slovakia_drops_people_in_the_mapper_too():
    with pytest.raises(Skip, match="natural person"):
        SLOVAKIA.mapper(PERSON)
    with pytest.raises(Skip, match="natural person"):
        SLOVAKIA.mapper(sk_entity(code="", form="Samostatne hospodáriaci roľník"))


def test_slovakia_fails_loudly_with_key_paths_never_values(capsys):
    part = f"{SK_BASE}/batch-init/init_2026-12-01_001.json.gz"
    odd = [{"ico_x": "12345678", "nazov": "Ján Novák s.r.o.", "adresa": {"ulica": "Tajná 1"}, "12345678": {}}]
    with pytest.raises(ValueError, match="first entity has") as err:
        sk_fetch(Gateway(files={part: gz(json.dumps(odd))}), f"sk-rpo|{part}", io.BytesIO())
    message = str(err.value)
    assert "adresa.ulica" in message and "nazov" in message and "keys that aren't field names" in message
    assert "Novák" not in message and "Tajná" not in message and "12345678" not in message
    assert events(capsys, "layout-unexpected")[0]["source"] == "sk-rpo"


def test_json_entities_reads_arrays_wrappers_and_lines_across_chunk_boundaries(monkeypatch):
    rows = [{"identifiers": [{"value": str(i)}], "n": 1.5 * i, "flag": i % 2 == 0, "none": None} for i in range(30)]

    def read(text, **kw):
        return list(json_entities(io.StringIO(text), lambda d: "identifiers" in d, "test", **kw))

    assert read(json.dumps(rows), chunk=7) == rows
    assert read(json.dumps({"total": 30, "meta": {"a": [1, 2]}, "results": rows}), chunk=5) == rows
    assert read("\n".join(json.dumps(r) for r in rows), chunk=3) == rows
    assert read(json.dumps(rows[:3]) + json.dumps(rows[3:]), chunk=11) == rows  # two documents, one after another
    monkeypatch.setattr(bulk_batch13, "WHOLE_OBJECT", 50)  # a wrapper too large to hold: streamed
    assert read(json.dumps({"total": 30, "results": rows, "after": "x"}), chunk=13) == rows
    with pytest.raises(ValueError, match="ends part-way|isn't closed"):
        read(json.dumps(rows)[:-40], chunk=9)
    with pytest.raises(ValueError, match="isn't JSON"):
        read("<html>", chunk=9)


# ---- Virginia ----

VA_FILES = {"corporation": ("XLSX", "corp.xlsx", "2026-03-24"),
            "llc-limited-liability-company": ("CSV", "llc.csv", "2026-03-25"),
            "limited-partnership": ("XLSX", "lp.xlsx", "2026-03-23"), "business-trusts": ("XLSX", "bt.xlsx", "2026-03-24")}


def va_url(name):
    return f"https://data.virginia.gov/dataset/{name}/resource/1/download/{VA_FILES[name][1]}"


def va_answers():
    return {VA_PACKAGE.format(name=name): {"success": True, "result": {"name": name, "resources": [
        {"format": "PDF", "url": "https://data.virginia.gov/notes.pdf", "last_modified": "2026-05-01T00:00:00"},
        {"format": kind, "url": va_url(name), "last_modified": f"{day}T14:00:00.1"}]}}
        for name, (kind, _, day) in VA_FILES.items()}


def test_virginia_finds_the_four_datasets_files_with_their_days():
    gateway = Gateway(va_answers())
    key, url = va_locate(gateway)
    assert key == "2026-03-25"
    assert url.split("|") == ["us-va-scc", *(f"{n}@{day}={va_url(n)}" for n, (_, _, day) in VA_FILES.items())]
    assert not any(w in " ".join(gateway.asked) for w in ("officer", "merger", "general-partnership", "lien", "psa"))


def test_virginia_locate_fails_loudly(capsys):
    trusts = VA_PACKAGE.format(name="business-trusts")
    answers = va_answers()
    answers[trusts]["result"]["resources"].pop()
    with pytest.raises(ValueError, match="no CSV or XLSX"):
        va_locate(Gateway(answers))
    with pytest.raises(ValueError, match="no result"):
        va_locate(Gateway({**va_answers(), trusts: {"success": False}}))
    assert [e["source"] for e in events(capsys, "layout-unexpected")] == ["us-va-scc"] * 2
    answers = va_answers()
    answers[trusts]["result"]["resources"][1]["url"] = "https://elsewhere.example/bt.xlsx"
    with pytest.raises(ValueError, match="unexpected place"):
        va_locate(Gateway(answers))


CORP = (b'"Corp-ID","Corp-Name","Corp-Status","Corp-Inc-Date","Corp-State-Inc","Corp-Street1","Corp-Street2",'
        b'"Corp-City","Corp-State","Corp-Zip","Corp-RA-Name","Corp-RA-Street1","Corp-RA-City"\n'
        b'"0123456  ","EXAMPLE WIDGETS, INC.          ","ACTIVE","1998-04-01","VA","100 MAIN ST","SUITE 2",'
        b'"RICHMOND","VA","23219","ROBERT AGENT","9 HOME LANE","HENRICO"\n'
        b'"F654321","D\xc9LAWARE HOLDINGS CORP","ACTIVE","2005-06-07","DE","1 Market St","","WILMINGTON","DE",'
        b'"19801","JANE AGENT","8 HOME CT","RICHMOND"\n'
        b'"F777777","CANADA NORTH LTD","CANCELLED","01/02/2003","ONTARIO, CANADA","","","","","","","",""\n')
LLC = (b"EntityID,EntityName,Status,FormationDate,Jurisdiction,City,State,Zip\n"
       b"S1234567,BLUE RIDGE LLC,ACTIVE,20190311,VIRGINIA,ROANOKE,VA,24011\n"
       b",NO ID LLC,ACTIVE,20190311,VA,,,\n")
LP = b"LP-ID,LP-Name,LP-Status\nL7654321,SHENANDOAH PARTNERS LP,ACTIVE\n"


def workbook(rows):
    """A workbook with shared strings; a number stays a number (as a date does in Excel)."""
    texts, lines = [], []
    for row in rows:
        cells = ""
        for i, v in enumerate(row):
            if isinstance(v, int):
                cells += f'<c r="{chr(65 + i)}1"><v>{v}</v></c>'
            elif v:
                cells += f'<c r="{chr(65 + i)}1" t="s"><v>{len(texts)}</v></c>'
                texts.append(v)
        lines.append(f"<row>{cells}</row>")
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}>" + "".join(f"<si><t>{t}</t></si>" for t in texts) + "</sst>")
        z.writestr("xl/worksheets/sheet1.xml", f"<worksheet {ns}><sheetData>{''.join(lines)}</sheetData></worksheet>")
    return buf.getvalue()


BT = workbook([["BT-ID", "BT-Name", "BT-Status", "BT-Inc-Date", "BT-State-Inc", "BT-RA-Name"],
               ["T0000001", "HARBOR TRUST", "ACTIVE", 36617, "VA", "ROBERT AGENT"], ["", "", ""]])


def va_files(**changed):
    files = {"corporation": CORP, "llc-limited-liability-company": LLC, "limited-partnership": LP,
             "business-trusts": BT, **changed}
    return {va_url(name): data for name, data in files.items()}


def test_virginia_reads_the_files_and_maps_them(capsys):
    gateway, out = Gateway(va_answers(), va_files()), io.BytesIO()
    written = va_fetch(gateway, va_locate(gateway)[1], out)
    data = out.getvalue()
    assert written == len(data) and b"AGENT" not in data and b"HOME" not in data
    read = events(capsys, "va-read")[0]
    assert read["rows"] == {"Corporation": 3, "Limited liability company": 2, "Limited partnership": 1,
                            "Business trust": 1}
    kept, why = mapped(VIRGINIA, VIRGINIA.read(io.BytesIO(data)))
    assert why == ["no entity ID or name"]
    by = {r["registrationNumber"]: r for r in kept}
    corp = by["0123456"]
    assert corp["directoryId"] == mint("US", "US-VA-SCC", "0123456") and corp["registrationAuthority"] == "US-VA-SCC"
    assert corp["legalName"] == "EXAMPLE WIDGETS, INC." and corp["legalForm"] == "Corporation"
    assert corp["legalJurisdiction"] == "US-VA" and corp["incorporationDate"] == "1998-04-01"
    assert corp["legalStatus"] == "ACTIVE" and corp["labels"] == ["as-of:2026-03-24"]
    assert corp["legalAddress"] == {"addressLines": ["100 MAIN ST", "SUITE 2"], "city": "RICHMOND", "region": "VA",
                                    "postalCode": "23219", "country": "US"}
    foreign = by["F654321"]
    assert foreign["legalName"] == "D\u00c9LAWARE HOLDINGS CORP"  # a cp1252 line
    assert foreign["legalJurisdiction"] == "US-DE" and "incorporationDate" not in foreign
    assert by["F777777"]["legalJurisdiction"] == "CA-ON" and "legalAddress" not in by["F777777"]
    llc = by["S1234567"]
    assert llc["legalForm"] == "Limited liability company" and llc["legalJurisdiction"] == "US-VA"
    assert llc["incorporationDate"] == "2019-03-11" and llc["labels"] == ["as-of:2026-03-25"]
    assert by["L7654321"]["legalForm"] == "Limited partnership" and "legalJurisdiction" not in by["L7654321"]
    trust = by["T0000001"]  # from a workbook, its date a serial number
    assert trust["legalForm"] == "Business trust" and trust["incorporationDate"] == "2000-04-01"


def test_virginia_fails_loudly_with_header_names(capsys):
    def fetch(data):
        gateway = Gateway(va_answers(), va_files(corporation=data))
        va_fetch(gateway, va_locate(gateway)[1], io.BytesIO())

    with pytest.raises(ValueError, match=r"the corporation file has \['Corp-Number-X', 'Corp-Title'\]"):
        fetch(b"Corp-Number-X,Corp-Title\n0123456,EXAMPLE\n")
    with pytest.raises(ValueError, match=r"has \['Corp-Number-X', 'Corp-Title'\]"):
        fetch(workbook([["Corp-Number-X", "Corp-Title"], ["0123456", "EXAMPLE"]]))
    with pytest.raises(ValueError, match="empty sheet"):
        fetch(workbook([]))
    with pytest.raises(ValueError, match="without a delimiter") as err:
        fetch(b"0123456EXAMPLE WIDGETS INC      ACTIVE19980401VA\n")
    assert "EXAMPLE" not in str(err.value)
    assert len(events(capsys, "layout-unexpected")) == 4


def jsonl(rows) -> io.BytesIO:
    return io.BytesIO(b"\n" + b"".join((json.dumps(r, ensure_ascii=False) + "\n").encode("utf-8") for r in rows))


def test_slovakia_keeps_one_entry_per_ico_the_current_one():
    # The first trial (2026-12-27) found about 1,400 IČOs with more than one entry; the screen kept the first, which
    # could be an ended one while a current one followed.
    ended = sk_entity("12345678", "Stará s.r.o.", terminated="2015-01-01")
    current = sk_entity("12345678", "Nová s.r.o.")
    other = sk_entity("23456789", "Iná s.r.o.")
    kept, why = mapped(SLOVAKIA, SLOVAKIA.read(jsonl([ended, current, other])))
    assert [r["legalName"] for r in kept] == ["Nová s.r.o.", "Iná s.r.o."]
    assert why == ["another entry of the same IČO is kept (a current one, else the latest)"]
    # order doesn't matter: the current entry wins wherever it is
    kept, _ = mapped(SLOVAKIA, SLOVAKIA.read(jsonl([current, ended])))
    assert [r["legalStatus"] for r in kept] == ["Registrovaný"]


def test_slovakia_prefers_an_entry_it_can_map_then_the_latest_established():
    unreviewed = sk_entity("12345678", "Neznáma", "999", "Ostatné")
    sro = sk_entity("12345678", "Príklad s.r.o.")
    kept, why = mapped(SLOVAKIA, SLOVAKIA.read(jsonl([sro, unreviewed])))
    assert [r["legalName"] for r in kept] == ["Príklad s.r.o."] and len(why) == 1
    older, newer = sk_entity("12345678", "Prvá s.r.o."), sk_entity("12345678", "Druhá s.r.o.")
    newer["establishment"] = "2011-05-05"
    kept, _ = mapped(SLOVAKIA, SLOVAKIA.read(jsonl([newer, older])))
    assert [r["legalName"] for r in kept] == ["Druhá s.r.o."]
    # an entry without an IČO passes through to the mapper, which says why it skips it
    kept, why = mapped(SLOVAKIA, SLOVAKIA.read(jsonl([sk_entity("", "Bez IČO s.r.o.")])))
    assert kept == [] and why == ["no IČO"]


def test_virginia_keeps_one_row_per_number_in_a_dataset_and_counts_numbers_in_two(capsys):
    # The first trial (2026-12-29): 22,418 records repeated a number already read.
    rows = [
        {"id": "00347815", "name": "SPARSE CORP", "_kind": "Corporation", "_asof": "2024-12-02"},
        {"id": "00347815", "name": "FULL CORP", "status": "ACTIVE", "place": "VA", "city": "RICHMOND",
         "state": "VA", "_kind": "Corporation", "_asof": "2024-12-02"},
        {"id": "00347815", "name": "FULL CORP", "status": "ACTIVE", "place": "VA", "city": "RICHMOND",
         "state": "Virginia", "_kind": "Limited partnership", "_asof": "2024-12-02"},
        {"id": "S1234567", "name": "BLUE RIDGE LLC", "place": "VA", "_kind": "Limited liability company"},
    ]
    kept, why = mapped(VIRGINIA, VIRGINIA.read(jsonl(rows)))
    assert [(r["legalName"], r["legalForm"]) for r in kept] == [
        ("FULL CORP", "Corporation"), ("FULL CORP", "Limited partnership"), ("BLUE RIDGE LLC", "Limited liability company")]
    assert why == ["another row of the same entity in its dataset is kept (the fullest, else the latest)"]
    seen = events(capsys, "va-repeats")
    assert len(seen) == 1 and seen[0]["rows"] == 4
    assert seen[0]["numbersInAnotherDataset"] == {"Corporation / Limited partnership": 1}
    assert seen[0]["stateShapes"] == {"(empty)": 2, "AA": 1, "AAAAAAAA": 1}  # shapes only, never values
    assert seen[0]["numberShapes"] == {"Corporation: 99999999": 2, "Limited partnership: 99999999": 1,
                                       "Limited liability company: A9999999": 1}
    assert "RICHMOND" not in json.dumps(seen) and "00347815" not in json.dumps(seen)
    assert seen[0]["unreadPlaces"] == {"Corporation: (empty)": 1} and seen[0]["unreadPlacesTotal"] == 1
    # a second read counts afresh
    mapped(VIRGINIA, VIRGINIA.read(jsonl(rows[:1])))
    assert events(capsys, "va-repeats")[0]["rows"] == 1


def test_virginia_a_tie_goes_to_the_later_row():
    first = {"id": "0000001", "name": "FIRST NAME INC", "place": "VA", "_kind": "Corporation"}
    later = {"id": "0000001", "name": "LATER NAME INC", "place": "VA", "_kind": "Corporation"}
    kept, _ = mapped(VIRGINIA, VIRGINIA.read(jsonl([first, later])))
    assert [r["legalName"] for r in kept] == ["LATER NAME INC"]


def workbook_sheets(sheets):
    """A workbook of several sheets of inline strings, in order."""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, rows in enumerate(sheets, 1):
            lines = "".join("<row>" + "".join(f'<c r="{chr(65 + i)}1" t="inlineStr"><is><t>{v}</t></is></c>'
                                              for i, v in enumerate(row) if v) + "</row>" for row in rows)
            z.writestr(f"xl/worksheets/sheet{n}.xml", f"<worksheet {ns}><sheetData>{lines}</sheetData></worksheet>")
    return buf.getvalue()


HEAD = ["LLC-ID", "LLC-Name", "LLC-Status", "LLC-State-Inc"]
# One corporation, so a test that shrinks the row limit doesn't find the corporation file at it.
CORP_ONE = b"".join(CORP.splitlines(keepends=True)[:2])


def llc(n):
    return [f"S{n:07d}", f"COMPANY {n} LLC", "ACTIVE", "VA"]


def test_virginia_reads_a_table_that_goes_on_in_further_sheets(capsys, monkeypatch):
    # The first trial read 1,048,570 LLCs: a worksheet's row limit. A larger table goes on in another sheet.
    monkeypatch.setattr(bulk_batch13, "XLSX_MAX_ROWS", 3)
    book = workbook_sheets([
        [HEAD, llc(1), llc(2)],              # full: header and two rows
        [HEAD, llc(3), llc(4)],              # the header again (skipped), full again
        [llc(5)],                            # no header, after a full sheet: the table goes on
        [["Notes"], ["Data as of March"]],   # not full before it, no header: left out
    ])
    gateway, out = Gateway(va_answers(), va_files(corporation=CORP_ONE, **{"llc-limited-liability-company": book})), io.BytesIO()
    va_fetch(gateway, va_locate(gateway)[1], out)
    read = events(capsys, "va-read")[0]
    assert read["rows"]["Limited liability company"] == 5
    assert read["sheets"]["Limited liability company"] == {"read": 3, "full": 2, "left out": 1, "last sheet full": 0}
    assert read["atRowLimit"] == []
    kept, _ = mapped(VIRGINIA, VIRGINIA.read(io.BytesIO(out.getvalue())))
    assert sorted(r["registrationNumber"] for r in kept if r["legalForm"] == "Limited liability company") == [
        f"S{n:07d}" for n in range(1, 6)]


def test_virginia_says_when_a_workbook_ends_on_a_full_sheet(capsys, monkeypatch):
    monkeypatch.setattr(bulk_batch13, "XLSX_MAX_ROWS", 3)
    book = workbook_sheets([[HEAD, llc(1), llc(2)]])  # full, and nothing after it: probably cut short
    gateway, out = Gateway(va_answers(), va_files(corporation=CORP_ONE, **{"llc-limited-liability-company": book})), io.BytesIO()
    va_fetch(gateway, va_locate(gateway)[1], out)
    read = events(capsys, "va-read")[0]
    assert read["atRowLimit"] == ["Limited liability company"]
    assert read["sheets"]["Limited liability company"]["last sheet full"] == 1

def test_slovakia_keeps_a_foreign_address_country_and_the_screen_passes_it():
    # The first trial (2026-12-27): 8 foreign branches had neither a jurisdiction nor a country: the mapper dropped
    # the address's country whenever it wasn't Slovakia.
    from lc_ingest.repair import Screen
    branch = sk_entity("22223333", "Pobočka", "931", "Organizačná zložka podniku zahraničnej osoby")
    branch["addresses"] = [{"street": "Hauptstraße", "buildingNumber": "1", "postalCodes": ["10115"],
                            "municipality": {"value": "Berlin"}, "country": {"value": "Nemecko", "code": "276"}}]
    record = SLOVAKIA.record(branch)
    assert "legalJurisdiction" not in record and record["legalAddress"]["country"] == "DE"
    assert Screen(date(2026, 12, 29)).record(record) is not None
    # by its Slovak name alone, by an English name, and a country given without a street or town
    for country, iso in (({"value": "Česká republika"}, "CZ"), ({"value": "Austria"}, "AT"),
                         ({"value": "Maďarsko", "code": "348"}, "HU")):
        branch["addresses"] = [{"country": country}]
        assert SLOVAKIA.record(branch)["legalAddress"] == {"country": iso}
    # a Slovak address stays SK, with or without the country written
    assert SLOVAKIA.record(sk_entity())["legalAddress"]["country"] == "SK"
    plain = sk_entity()
    del plain["addresses"][0]["country"]
    assert SLOVAKIA.record(plain)["legalAddress"]["country"] == "SK"
    # no place at all: the screen marks it anomalous
    branch["addresses"] = [{"country": {"value": "Neznáma krajina"}}]
    record = SLOVAKIA.record(branch)
    assert "legalAddress" not in record
    assert Screen(date(2026, 12, 29)).record(record) is None
    # nor does an address entry with nothing in it make a foreign branch Slovak
    for blank in ({"validFrom": "2020-01-01"}, {"street": ""}, {"country": {}}):
        branch["addresses"] = [blank]
        assert "legalAddress" not in SLOVAKIA.record(branch)
    branch["addresses"] = [{"country": {"code": "SVK"}}]
    assert SLOVAKIA.record(branch)["legalAddress"] == {"country": "SK"}


def test_virginia_counts_the_places_of_formation_it_cannot_read(capsys):
    # The 2026-12-30 trial: 113 foreign entities (numbers starting F) with neither a jurisdiction nor a country. The
    # read counts each unread place of formation (a state or country, never an address) so the mapper can learn it.
    rows = [
        {"id": "F0000001", "name": "ONE FOREIGN INC", "place": "DE", "_kind": "Corporation"},
        {"id": "F0000002", "name": "TWO FOREIGN INC", "place": "Elbonia", "_kind": "Corporation"},
        {"id": "F0000003", "name": "THREE FOREIGN INC", "place": "ELBONIA", "_kind": "Corporation"},
        {"id": "T0000004", "name": "FOUR FOREIGN LLC", "place": "", "city": "RICHMOND", "state": "VA",
         "_kind": "Limited liability company"},
    ]
    mapped(VIRGINIA, VIRGINIA.read(jsonl(rows)))
    seen = events(capsys, "va-repeats")[0]
    assert seen["unreadPlaces"] == {"Corporation: ELBONIA": 2, "Limited liability company: (empty)": 1}
    assert seen["unreadPlacesTotal"] == 3
    assert "RICHMOND" not in json.dumps(seen)  # never an address


def test_virginia_says_when_a_csv_holds_a_full_sheets_rows(capsys, monkeypatch):
    # The 2026-12-31 trial: the LLC dataset was a CSV of exactly a sheet's rows less its header (1,048,575), saved
    # from a full sheet and probably cut there. The sheet counts only looked at workbooks, so it passed unflagged.
    monkeypatch.setattr(bulk_batch13, "XLSX_MAX_ROWS", 3)
    full = b"LLC-ID,LLC-Name,LLC-Status,LLC-State-Inc\nS0000001,ONE LLC,ACTIVE,VA\nS0000002,TWO LLC,ACTIVE,VA\n"
    gateway, out = Gateway(va_answers(), va_files(corporation=CORP_ONE, **{"llc-limited-liability-company": full})), io.BytesIO()
    va_fetch(gateway, va_locate(gateway)[1], out)
    read = events(capsys, "va-read")[0]
    assert read["rows"]["Limited liability company"] == 2
    assert read["atRowLimit"] == ["Limited liability company"]
    assert read["sheets"]["Limited liability company"] == {"csv": 1, "last sheet full": 1}
    # one row fewer is not at the limit
    short = full.rsplit(b"S0000002", 1)[0]
    gateway, out = Gateway(va_answers(), va_files(corporation=CORP_ONE, **{"llc-limited-liability-company": short})), io.BytesIO()
    va_fetch(gateway, va_locate(gateway)[1], out)
    read = events(capsys, "va-read")[0]
    assert read["atRowLimit"] == [] and read["sheets"]["Limited liability company"] == {"csv": 1, "last sheet full": 0}


@pytest.mark.parametrize("state, region, country", [
    ("VIRGINIA", "VA", "US"), ("New York", "NY", "US"), ("DISTRICT OF COLUMBIA", "DC", "US"), ("VA", "VA", "US"),
    ("WEST VIRGINIA", "WV", "US"), ("ONTARIO", "ONTARIO", None), ("", None, None)])
def test_virginia_reads_an_address_state_written_in_words(state, region, country):
    # The 2026-12-31 trial: 0% of addresses had a country. The files write most states in words ("VIRGINIA"), and
    # only a two-letter code made an address American. A foreign region is kept as written, with no country.
    record = VIRGINIA.record({"id": "S1234567", "name": "BLUE RIDGE LLC", "place": "VA", "city": "ROANOKE",
                              "state": state, "zip": "24011", "_kind": "Limited liability company"})
    address = record["legalAddress"]
    assert address.get("region") == region and address.get("country") == country


def test_virginia_foreign_entity_with_an_unread_place_keeps_its_country_from_the_address():
    # The 2026-12-31 trial: 113 entities whose place of formation the mapper can't read had neither a jurisdiction nor
    # a country, though most have an American address written in words. With the state read, the screen passes them;
    # one with no address and no readable place is still anomalous.
    from lc_ingest.repair import Screen
    row = {"id": "F0278970", "name": "FAR AWAY CORP", "place": "KO", "street1": "1 MAIN ST", "city": "ARLINGTON",
           "state": "VIRGINIA", "zip": "22201", "_kind": "Corporation"}
    record = VIRGINIA.record(row)
    assert "legalJurisdiction" not in record and record["legalAddress"]["country"] == "US"
    assert Screen(date(2026, 12, 31)).record(record) is not None
    bare = VIRGINIA.record({**row, "street1": "", "city": "", "state": "", "zip": ""})
    assert "legalAddress" not in bare
    assert Screen(date(2026, 12, 31)).record(bare) is None
