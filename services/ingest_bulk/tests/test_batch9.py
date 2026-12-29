"""Batch 9 (2026-12-22), on trial: Lithuania's JAR, Moldova's State Register, Québec's register and Colombia's RUES.
The files here are synthetic, in the layouts of the samples the owner downloaded."""

import io
import tarfile
import zipfile
from urllib.parse import parse_qs, urlparse

import pytest

from lc_core.directory_id import mint
from lc_core.status import default
from lc_ingest.bulk_batch9 import CO_URL, COLOMBIA, LITHUANIA, MOLDOVA, QUEBEC, co_check_digit, md_locate
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES


def category(source, word):
    found, mapped = default().category(source, word)
    assert mapped, f"{source}: {word!r} is not in config/status.yaml"
    return found


def mapped(profile, data: bytes):
    kept, why = [], []
    for row in profile.read(io.BytesIO(data)):
        try:
            kept.append(profile.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


def test_the_four_profiles_are_registered():
    for source, profile in (("lt-jar", LITHUANIA), ("md-asp", MOLDOVA), ("ca-qc-req", QUEBEC), ("co-rues", COLOMBIA)):
        assert PROFILES[source] is profile


def bundle(files: dict) -> bytes:
    """An owner-supplied bundle (data-downloads' copy workflow): a gzipped tar of the source's folder."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def test_lithuania_and_quebec_read_the_owner_supplied_intake():
    """The registers' sites refused the daily job (Lithuania: 403) or put the file behind an agree-before-download
    page (Québec), 2026-12-22: both read the bundle data-downloads copies to intake/<source>/."""
    for profile in (LITHUANIA, QUEBEC):
        assert profile.extension == ".tar.gz" and profile.file_url == "" and profile.tidy is not None
        assert profile.fetch is not None and profile.locate is not None


# ---- Lithuania ----

LT_HEAD = "number,name,form_code,form,status,registered,deregistered,address\n"
LT_REG = (
    '110003978,"Uždaroji akcinė bendrovė ""Pavyzdys""",310,Uždaroji akcinė bendrovė,Teisinis stat neįregistruotas,'
    '1991-04-25,,"Vilnius, S. Stanevičiaus g. 95, LT-07114"\n'
    '300000002,UAB Pavyzdys filialas,311,UAB filialas,Teisinis stat neįregistruotas,2010-01-01,,'
    '"Klaipėda, Turgaus g. 1, LT-91001"\n'
    '300000003,Foreign GmbH filialas,490,Užsienio juridinio asmens filialas,Likviduojamas,2015-01-01,,'
    '"Vilnius, Gedimino pr. 1, LT-01103"\n'
)
LT_DEREG = (
    "110000291,Bendra įmonė STT Inc.,310,Uždaroji akcinė bendrovė,,1991-03-11,2002-03-22,Vilnius\n"
    "110000999,Nauja forma,990,Nauja forma,,1991-03-11,2002-03-22,Vilnius\n"
)


def lt_bundle(rows: str) -> bytes:
    return bundle({"lt/manifest.csv": "path,rows,original_file,original_sha256\n",
                   "lt/register/2026-12-22/entities-01.csv": LT_HEAD + rows})


def test_lithuania_records():
    kept, why = mapped(LITHUANIA, lt_bundle(LT_REG))
    assert why == ["a branch or representative office of a Lithuanian legal person (part of its parent)"]
    company, foreign = kept
    assert company["directoryId"] == mint("LT", "LT-JAR", "110003978")
    assert company["legalName"] == 'Uždaroji akcinė bendrovė "Pavyzdys"' and company["legalJurisdiction"] == "LT"
    assert company["legalAddress"] == {"addressLines": ["Vilnius, S. Stanevičiaus g. 95"], "postalCode": "LT-07114",
                                       "country": "LT"}
    assert company["incorporationDate"] == "1991-04-25"
    assert category("lt-jar", company["legalStatus"]) == "active"
    # A foreign legal person's branch: no Lithuanian jurisdiction, and its registration is not an incorporation.
    assert "legalJurisdiction" not in foreign and "incorporationDate" not in foreign
    assert category("lt-jar", foreign["legalStatus"]) == "in-liquidation"
    gone, why = mapped(LITHUANIA, lt_bundle(LT_DEREG))
    assert why == ["legal form not reviewed: 990"]
    assert gone[0]["legalStatus"] == "Išregistruotas" and gone[0]["dissolutionDate"] == "2002-03-22"
    assert gone[0]["legalAddress"] == {"city": "Vilnius", "country": "LT"}
    assert category("lt-jar", gone[0]["legalStatus"]) == "dissolved"
    # People's businesses are never in the bundle (data-downloads' clean_lt.py); one that got in is still skipped.
    people, why = mapped(LITHUANIA, lt_bundle("300000001,Jono Jonaičio IĮ,810,Individuali įmonė,,2005-01-01,,Kaunas\n"))
    assert people == [] and why == ["an individual enterprise, partnership or family home (people)"]


def test_lithuania_names_missing_columns_never_values():
    with pytest.raises(ValueError, match="missing columns"):
        list(LITHUANIA.read(io.BytesIO(bundle({"lt/register/2026-12-22/entities-01.csv": "number,name\n1,x\n"}))))


# ---- Moldova ----

def workbook(rows) -> bytes:
    """A minimal .xlsx (inline strings) holding ``rows`` on its first sheet."""
    def cell(ref, value):
        if isinstance(value, (int, float)):
            return f'<c r="{ref}"><v>{value}</v></c>'
        text = str(value).replace("&", "&amp;").replace("<", "&lt;")
        return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'
    body = "".join(f'<row r="{i + 1}">' + "".join(cell(f"{chr(65 + j)}{i + 1}", v) for j, v in enumerate(r) if v != "")
                   + "</row>" for i, r in enumerate(rows))
    sheet = ('<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/'
             f'spreadsheetml/2006/main"><sheetData>{body}</sheetData></worksheet>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("xl/workbook.xml", "<workbook/>")
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return out.getvalue()


MD_HEAD = ["IDNO/ Cod fiscal", "Data înregistrării", "Denumirea completă", "Forma org./jurid.", "Adresa",
           "Codul unităţii administrativ-teritoriale (CUATM)", "Lista conducătorilor (cu indicarea rolurilor)",
           "Lista fondatorilor (cu indicarea cotei părţi în capitalul social %)", "Genuri de activitate nelicentiate",
           "Genuri de activitate licentiate", "Data lichidării"]
MD_ROWS = [
    ["", "", "", "Date din Registrul de stat ... (starea pînă la 21.12.2026)"],
    MD_HEAD,
    ["1003600000001", 36000, 'SOCIETATEA CU RASPUNDERE LIMITATA "EXEMPLU"', "Societate cu răspundere limitată",
     "MD-2008, CHIȘINĂU, Primăverii, 12", "120", "POPESCU ION [Administrator]", "POPESCU ION", "", "", ""],
    ["1003600000001", 30000, 'SRL "EXEMPLU" (old row)', "Societate cu răspundere limitată", "", "", "", "", "", "",
     40000],
    ["1003600000002", 33604, 'INTREPRINDEREA INDIVIDUALA "ION"', "Întreprindere individuală",
     "MD-3100, BĂLȚI", "300", "ION [Administrator]", "ION", "", "", ""],
    ["", 33604, 'SRL "VECHI"', "Societate cu răspundere limitată", "MD-3501, ORHEI", "", "", "", "", "", ""],
    ["1003600000003", 40000, "Foreign Ltd Sucursala", "Sucursala întreprinderii nerezidente străine",
     "MD-2001, CHIȘINĂU, Ștefan cel Mare, 1", "", "", "", "", "", 41000],
]


def test_moldova_records_never_read_people_columns():
    kept, why = mapped(MOLDOVA, workbook(MD_ROWS))
    assert sorted(why) == ["an individual enterprise, peasant household or partnership (people)", "no 13-digit IDNO"]
    company = next(r for r in kept if r["registrationNumber"] == "1003600000001")
    assert company["directoryId"] == mint("MD", "MD-IDNO", "1003600000001")
    assert company["legalName"] == 'SOCIETATEA CU RASPUNDERE LIMITATA "EXEMPLU"'  # the row not liquidated wins
    assert company["incorporationDate"] == "1998-07-24" and company["legalStatus"] == "Înregistrată"
    assert company["legalAddress"] == {"addressLines": ["CHIȘINĂU, Primăverii, 12"], "postalCode": "MD-2008",
                                       "country": "MD"}
    assert "POPESCU" not in repr(kept)
    branch = next(r for r in kept if r["registrationNumber"] == "1003600000003")
    assert "legalJurisdiction" not in branch and "incorporationDate" not in branch
    assert branch["legalStatus"] == "Lichidată" and branch["dissolutionDate"] == "2012-04-01"
    assert category("md-asp", "Înregistrată") == "active" and category("md-asp", "Lichidată") == "dissolved"


class Catalogue:
    def __init__(self, resources):
        self.resources = resources

    def get_json(self, url):
        return {"result": {"resources": self.resources}}


def test_moldova_takes_the_newest_workbook():
    base = "https://dataset.gov.md/dataset/x/resource/"
    key, url = md_locate(Catalogue([
        {"name": "Informații la data de 15.12.2026", "format": "XLSX", "url": base + "a/download/company_2026.12.15.xlsx"},
        {"name": "Informații la data de 21.12.2026", "format": "XLSX", "url": "http://dataset.gov.md/dataset/x/resource/b/download/c.xlsx"},
        {"name": "Descriere", "format": "PDF", "url": base + "c/download/d.pdf"}]))
    assert key == "2026-12-21" and url == "https://dataset.gov.md/dataset/x/resource/b/download/c.xlsx"
    with pytest.raises(ValueError, match="unexpected place"):
        md_locate(Catalogue([{"name": "Informații la data de 21.12.2026", "format": "XLSX",
                              "url": "https://elsewhere.example/c.xlsx"}]))


# ---- Québec ----

QC_HEAD = ("neq,form,form_text,status,status_text,bankrupt,regime,constituted,status_date,name,other_names,"
           "line1,line2,line3,line4\n")
QC = bundle({"qc/manifest.csv": "path,rows,original_file,original_sha256\n",
             "qc/register/2026-12-15/entities-01.csv": QC_HEAD
             + "1140000002,CIE,Société par actions ou compagnie,RD,Radiée sur demande,O,CANADA,1980-01-01,2015-05-05,"
               "FEDERAL LTD,,,,,\n"
             + "1140000003,CIE,Société par actions ou compagnie,RO,Radiée d'office,,QUÉBEC,1990-01-01,2012-03-03,"
               "ANCIENNE INC.,,1 rue,Québec,,G1G 1G1\n"
             + "1140030355,CIE,Société par actions ou compagnie,IM,Immatriculée,,QUÉBEC,1994-01-05,1997-07-17,"
               "EXEMPLE INC.,BOUTIQUE EXEMPLE|EXAMPLE INC.,\"2707, CAZENEUVE\",SAINT-LAURENT (QUÉBEC),,H4R1Z7\n"
             + "1160000001,CIE,Société par actions ou compagnie,AI,,,QUÉBEC,,,FUTURE INC.,,,,,\n"
             + "2240000001,IND,Entreprise individuelle,IM,Immatriculée,,,,,JEAN TREMBLAY,,1 rue Privée,,,\n"})


def test_quebec_records_and_people_never_read():
    kept, why = mapped(QUEBEC, QC)
    # People's businesses are never in the bundle (data-downloads' clean_qc.py); one that got in is still skipped.
    assert why == ["a notice of intention to constitute (not yet constituted)",
                   "an individual enterprise, partnership or group of persons (people)"]
    assert "TREMBLAY" not in repr(kept) and "Privée" not in repr(kept)
    federal, gone, company = kept
    assert company["directoryId"] == mint("CA", "CA-QC-NEQ", "1140030355")
    assert company["legalName"] == "EXEMPLE INC." and company["otherNames"] == ["BOUTIQUE EXEMPLE", "EXAMPLE INC."]
    assert company["legalForm"] == "Société par actions ou compagnie" and company["legalJurisdiction"] == "CA-QC"
    assert company["legalAddress"] == {"addressLines": ["2707, CAZENEUVE", "SAINT-LAURENT (QUÉBEC)"],
                                       "postalCode": "H4R 1Z7", "country": "CA"}
    assert company["incorporationDate"] == "1994-01-05" and category("ca-qc-req", company["legalStatus"]) == "active"
    # A federal company struck from Québec's register on request has left Québec; its address isn't disclosed.
    assert federal["legalJurisdiction"] == "CA" and "legalAddress" not in federal and "dissolutionDate" not in federal
    assert federal["legalStatus"] == "Radiée sur demande (constituée hors Québec): en faillite"
    assert category("ca-qc-req", federal["legalStatus"]) == "inactive"
    # A Québec company struck off: its last name, and the date it was struck off.
    assert gone["legalName"] == "ANCIENNE INC." and gone["dissolutionDate"] == "2012-03-03"
    assert category("ca-qc-req", gone["legalStatus"]) == "struck-off"


def test_quebec_jurisdiction_from_the_regimes_place():
    from lc_ingest.bulk_batch9 import qc_jurisdiction
    assert qc_jurisdiction("QUÉBEC") == "CA-QC" and qc_jurisdiction("TERRE-NEUVE ET LABRADOR") == "CA-NL"
    assert qc_jurisdiction("CANADA: Loi canadienne sur les sociétés par actions") == "CA"
    assert qc_jurisdiction("Autre loi étrangère") is None and qc_jurisdiction("") is None



def test_quebec_reads_places_outside_canada():
    """2026-12-27 trial: 11,143 records had neither a jurisdiction nor a country. A regime's place outside Canada,
    and an address abroad, are read now; anything unknown stays unknown."""
    from datetime import date

    from lc_ingest.bulk_batch9 import qc_address, qc_jurisdiction, qc_record
    from lc_ingest.repair import Screen

    assert qc_jurisdiction("DELAWARE : General Corporation Law") == "US-DE"
    assert qc_jurisdiction("CALIFORNIE") == "US-CA" and qc_jurisdiction("Floride") == "US-FL"
    assert qc_jurisdiction("ÉTATS-UNIS") == "US" and qc_jurisdiction("ROYAUME-UNI") == "GB"
    assert qc_jurisdiction("FRANCE : Code de commerce") == "FR" and qc_jurisdiction("Cayman Islands") == "KY"
    assert qc_jurisdiction("QUÉBEC") == "CA-QC" and qc_jurisdiction("Autre loi étrangère") is None
    assert qc_address(["1 RUE DE RIVOLI", "PARIS", "FRANCE"]) == {"addressLines": ["1 RUE DE RIVOLI", "PARIS"],
                                                                 "country": "FR"}
    assert qc_address(["10 MAIN ST", "NEW YORK NY 10001"])["country"] == "US"
    assert qc_address(["1 RUE", "MONTRÉAL (QUÉBEC) H2X 1Y4"])["country"] == "CA"
    assert qc_address(["1 RUE", "G1G 1G1"]) == {"addressLines": ["1 RUE"], "postalCode": "G1G 1G1", "country": "CA"}
    assert "country" not in qc_address(["1 RUE", "QUELQUE PART"])
    row = {"neq": "3348000001", "form": "CIE", "formText": "Société par actions ou compagnie", "status": "IM",
           "statusText": "Immatriculée", "regime": "DELAWARE", "names": ["FOREIGN CORP"], "lines": []}
    assert Screen(date(2026, 12, 27)).record(qc_record(row)) is not None
    nowhere = qc_record({**row, "regime": "Autre loi étrangère"})
    assert not nowhere.get("legalJurisdiction") and not nowhere.get("legalAddress")  # still anomalous, never guessed


# ---- Colombia ----

CO_HEAD = ("codigo_camara,camara_comercio,matricula,razon_social,sigla,clase_identificacion,nit,digito_verificacion,"
           "cod_ciiu_act_econ_pri,fecha_matricula,fecha_cancelacion,organizacion_juridica,estado_matricula,"
           "codigo_categoria_matricula\n")


def nit_row(chamber, matricula, name, nit, check, registered, cancelled, kind, status, cls="NIT"):
    return (f"{chamber},CAMARA,{matricula},{name},,{cls},{nit},{check},6910,{registered},{cancelled},{kind},"
            f"\"{status}\",01\n")


def test_colombia_check_digit():
    assert co_check_digit("890903938") == 8  # Bancolombia, NIT 890.903.938-8
    assert co_check_digit("899999068") == 1  # Ecopetrol, NIT 899.999.068-1


def test_colombia_groups_a_company_across_chambers_and_never_merges_on_a_guess():
    nit, check = "890903938", "8"
    data = (CO_HEAD
            + nit_row("04", "000111", "SIN NIT SAS", "", "", "20100101", "", "SOCIEDADES POR ACCIONES SIMPLIFICADAS SAS",
                      "ACTIVA", "SIN IDENTIFICACION")
            + nit_row("21", "000555", "PERSONA", "79000000", "1", "20100101", "", "SOCIEDAD LIMITADA", "ACTIVA",
                      "CEDULA DE CIUDADANIA")
            + nit_row("04", "000222", "EMPRESA SA", nit, check, "19900101", "20200101", "SOCIEDAD ANONIMA",
                      "MATRÍCULA CANCELADA POR TRASLADO DE DOMICILIO")
            + nit_row("21", "000333", "EMPRESA SA", nit, check, "20200101", "", "SOCIEDAD ANONIMA",
                      "MATRÍCULA NUEVA, CONSTITUCIÓN POR TRASLADO")
            + nit_row("04", "000444", "MALA SAS", "890903939", "8", "20000101", "20100101",
                      "SOCIEDADES POR ACCIONES SIMPLIFICADAS SAS", "CANCELADA"))
    kept, why = mapped(COLOMBIA, data.encode("utf-8"))
    assert why == ["identified by a personal document"]
    no_nit, bad_nit, company = sorted(kept, key=lambda r: ("-" not in r["registrationNumber"], r["registrationNumber"]))
    assert no_nit["directoryId"] == mint("CO", "CO-RUES", "04-111") and no_nit["registrationNumber"] == "04-111"
    # One entity for the NIT: the matrícula still open wins, dated from the first chamber's registration.
    assert company["directoryId"] == mint("CO", "CO-NIT", nit) and company["registrationNumber"] == nit
    assert company["incorporationDate"] == "1990-01-01" and "dissolutionDate" not in company
    assert category("co-rues", company["legalStatus"]) == "active"
    # A wrong check digit: not a NIT we can trust, so its chamber and matrícula identify it.
    assert bad_nit["directoryId"] == mint("CO", "CO-RUES", "04-444") and bad_nit["dissolutionDate"] == "2010-01-01"
    assert category("co-rues", bad_nit["legalStatus"]) == "dissolved"


def test_colombias_numbers_match_its_declared_schemes_and_a_trial_measures_them():
    # docs/source-trials.md item 6: a NIT or <chamber>-<matrícula>, by design (config/sources.yaml number_schemes)
    import re
    from datetime import date

    from ingest_bulk.job import quality_for
    from lc_core.sources import number_schemes

    schemes = {name: re.compile(p) for name, p in number_schemes("co-rues").items()}
    data = (CO_HEAD + nit_row("04", "000111", "SIN NIT SAS", "", "", "20100101", "", "SOCIEDAD SAS", "ACTIVA",
                              "SIN IDENTIFICACION")
            + nit_row("55", "0001234567", "OTRA SAS", "", "", "20100101", "", "SOCIEDAD SAS", "ACTIVA", "SIN IDENTIFICACION")
            + nit_row("21", "000333", "EMPRESA SA", "890903938", "8", "20200101", "", "SOCIEDAD ANONIMA", "ACTIVA"))
    kept, _ = mapped(COLOMBIA, data.encode("utf-8"))
    matched = {r["registrationNumber"]: [n for n, p in schemes.items() if p.fullmatch(r["registrationNumber"])] for r in kept}
    assert matched == {"04-111": ["chamber-matrícula"], "55-1234567": ["chamber-matrícula"], "890903938": ["NIT"]}
    q = quality_for(COLOMBIA, "trial", date(2026, 12, 27))()
    for r in kept:
        q.add(r)
    out = q.summary()
    assert out["numberSchemes"] == {"NIT": 1, "chamber-matrícula": 2, "(none)": 0} and out["schemeShare"] == 100.0


def test_colombia_never_asks_for_people():
    query = parse_qs(urlparse(CO_URL).query)
    select = query["$select"][0].split(",")
    for column in ("representante_legal", "num_identificacion_representante_legal", "primer_nombre",
                   "primer_apellido", "numero_identificacion"):
        assert column not in select
    assert query["$where"] == ["codigo_categoria_matricula='01'"] and query["$order"][0].startswith("nit")


def test_quebec_reads_a_place_named_at_the_end_of_the_last_address_line():
    # 2026-12-28 trial: companies constituted outside Québec whose address named its place only at a line's end.
    from lc_ingest.bulk_batch9 import qc_address, qc_tail_country
    assert qc_address(["1 HIGH ST", "LONDON W1 ENGLAND"])["country"] == "GB"
    assert qc_address(["1 RUE", "PARIS 75008 FRANCE"])["country"] == "FR"
    assert qc_address(["1 AVE", "CALGARY, ALBERTA"])["country"] == "CA"
    assert qc_address(["1 AVE", "VANCOUVER COLOMBIE-BRITANNIQUE"])["country"] == "CA"
    assert qc_address(["1 MAIN ST", "DOVER, DELAWARE"])["country"] == "US"
    assert qc_tail_country("JERSEY CITY, NEW JERSEY") == "US"  # the longest ending wins: never Jersey
    assert qc_tail_country("ST HELIER JERSEY") == "JE"
    assert qc_tail_country("SAN JUAN PUERTO RICO") == ""  # in both tables: unknown, never guessed
    assert qc_tail_country("MONTREAL QC") == "" and qc_tail_country("SAN JOSE CA") == ""  # codes aren't read
    assert "country" not in qc_address(["1 RUE DE FRANCE"])  # a one-line address is a street
