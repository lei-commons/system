"""Batch 9 (2026-12-22), on trial: Lithuania's JAR, Moldova's State Register, Québec's register and Colombia's RUES.
The files here are synthetic, in the layouts of the samples the owner downloaded."""

import io
import zipfile
from datetime import date
from urllib.parse import parse_qs, urlparse

import pytest

from lc_core.directory_id import mint
from lc_core.status import default
from lc_ingest.bulk_batch9 import (CO_URL, COLOMBIA, LITHUANIA, MOLDOVA, QUEBEC, co_check_digit, lt_link,
                                   md_locate, qc_locate)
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


# ---- Lithuania ----

class Page:
    """A gateway serving one HTML page."""

    def __init__(self, html):
        self.html, self.asked = html, []

    def open(self, target):
        self.asked.append(target)
        resp = io.BytesIO(self.html.encode("utf-8"))

        class Conn:
            def close(self):
                pass
        return Conn(), resp


LT_HTML = """<html><body>
<a href="/aduomenys/?byla=JAR_IREGISTRUOTI.csv">CSV</a> <a href="/aduomenys/?byla=JAR_IREGISTRUOTI.xlsx">XLS</a>
<a href="https://www.registrucentras.lt/aduomenys/?byla=JAR_ISREGISTRUOTI.csv&amp;x=1">CSV</a>
</body></html>"""


def test_lithuania_finds_each_csv_on_the_page_and_runs_daily():
    page = Page(LT_HTML)
    assert lt_link("JAR_IREGISTRUOTI")(page) == "https://www.registrucentras.lt/aduomenys/?byla=JAR_IREGISTRUOTI.csv"
    assert lt_link("JAR_ISREGISTRUOTI")(page) == \
        "https://www.registrucentras.lt/aduomenys/?byla=JAR_ISREGISTRUOTI.csv&x=1"
    assert [name for name, _ in LITHUANIA.parts] == ["registered", "deregistered"]
    assert LITHUANIA.key(date(2026, 12, 22)) == "2026-12-22"


def test_lithuania_refuses_a_missing_link_or_another_host():
    with pytest.raises(ValueError, match="expected one CSV link"):
        lt_link("JAR_IREGISTRUOTI")(Page("<a href='/other.csv'>x</a>"))
    with pytest.raises(ValueError, match="unexpected host"):
        lt_link("JAR_IREGISTRUOTI")(Page("<a href='https://elsewhere.example/JAR_IREGISTRUOTI.csv'>x</a>"))


LT_REG = (
    "ja_kodas|ja_pavadinimas|adresas|ja_reg_data|form_kodas|form_pavadinimas|stat_kodas|stat_pavadinimas|"
    "stat_data_nuo|formavimo_data\n"
    '110003978|"Uždaroji akcinė bendrovė ""Pavyzdys"""|Vilnius, S. Stanevičiaus g. 95, LT-07114|1991-04-25|310|'
    "Uždaroji akcinė bendrovė|0|Teisinis stat neįregistruotas|2025-03-04|2026-12-22\n"
    "300000001|Jono Jonaičio IĮ|Kaunas, Laisvės al. 1, LT-44001|2005-01-01|810|Individuali įmonė|0|"
    "Teisinis stat neįregistruotas|2005-01-01|2026-12-22\n"
    "300000002|UAB Pavyzdys filialas|Klaipėda, Turgaus g. 1, LT-91001|2010-01-01|311|UAB filialas|0|"
    "Teisinis stat neįregistruotas|2010-01-01|2026-12-22\n"
    "300000003|Foreign GmbH filialas|Vilnius, Gedimino pr. 1, LT-01103|2015-01-01|490|"
    "Užsienio juridinio asmens filialas|7|Likviduojamas|2020-01-01|2026-12-22\n"
)
LT_DEREG = (
    "ja_kodas|ja_pavadinimas|adresas|ja_reg_data|form_kodas|form_pavadinimas|isreg_data|formavimo_data\n"
    "110000291|Bendra įmonė STT Inc.|Vilnius|1991-03-11|310|Uždaroji akcinė bendrovė|2002-03-22|2026-12-22\n"
    "110000999|Nauja forma|Vilnius|1991-03-11|990|Nauja forma|2002-03-22|2026-12-22\n"
)


def test_lithuania_records():
    kept, why = mapped(LITHUANIA, LT_REG.encode("utf-8"))
    assert why == ["an individual enterprise, partnership or family home (people)",
                   "a branch or representative office of a Lithuanian legal person (part of its parent)"]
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
    gone, why = mapped(LITHUANIA, LT_DEREG.encode("utf-8"))
    assert why == ["legal form not reviewed: 990"]
    assert gone[0]["legalStatus"] == "Išregistruotas" and gone[0]["dissolutionDate"] == "2002-03-22"
    assert gone[0]["legalAddress"] == {"city": "Vilnius", "country": "LT"}
    assert category("lt-jar", gone[0]["legalStatus"]) == "dissolved"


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

def qc_zip(entreprises, names) -> bytes:
    ent_head = ("NEQ,IND_FAIL,DAT_IMMAT,COD_REGIM_JURI,COD_INTVAL_EMPLO_QUE,DAT_CESS_PREVU,COD_STAT_IMMAT,COD_FORME_JURI,"
                "DAT_STAT_IMMAT,COD_REGIM_JURI_CONSTI,DAT_DEPO_DECLR,AN_DECL,AN_PROD,DAT_LIMIT_PROD,AN_PROD_PRE,"
                "DAT_LIMIT_PROD_PRE,DAT_MAJ_INDEX_NOM,COD_ACT_ECON_CAE,NO_ACT_ECON_ASSUJ,DESC_ACT_ECON_ASSUJ,"
                "COD_ACT_ECON_CAE2,NO_ACT_ECON_ASSUJ2,DESC_ACT_ECON_ASSUJ2,NOM_LOCLT_CONSTI,DAT_CONSTI,"
                "IND_CONVEN_UNMN_ACTNR,IND_RET_TOUT_POUVR,IND_LIMIT_RESP,DAT_DEB_RESP,DAT_FIN_RESP,OBJET_SOC,"
                "NO_MTR_VOLONT,ADR_DOMCL_ADR_DISP,ADR_DOMCL_LIGN1_ADR,ADR_DOMCL_LIGN2_ADR,ADR_DOMCL_LIGN3_ADR,"
                "ADR_DOMCL_LIGN4_ADR\n")
    rows = []
    for neq, fail, regime, status, form, status_date, consti, disp, l1, l2, l4 in entreprises:
        rows.append(f"{neq},{fail},2000-01-01,{regime},N,,{status},{form},{status_date},,,,,,,,,,,,,,,,{consti},"
                    f",,,,,,,{disp},\"{l1}\",\"{l2}\",,{l4}\n")
    nom = "NEQ,NOM_ASSUJ,NOM_ASSUJ_LANG_ETRNG,STAT_NOM,TYP_NOM_ASSUJ,DAT_INIT_NOM_ASSUJ,DAT_FIN_NOM_ASSUJ\n" + "".join(
        ",".join(n) + "\n" for n in names)
    dom = ("TYP_DOM_VAL,COD_DOM_VAL,VAL_DOM_FRAN\nFORM_JURI,CIE,Société par actions ou compagnie\n"
           "FORM_JURI,IND,Entreprise individuelle\nSTAT_IMMAT,IM,Immatriculée\nSTAT_IMMAT,RO,Radiée d'office\n"
           "STAT_IMMAT,RD,Radiée sur demande\nREGIM_JURI,024,QUÉBEC : Loi sur les sociétés par actions (RLRQ, C. S-31.1)\n"
           "REGIM_JURI,104,\"CANADA: Loi canadienne sur les sociétés par actions, L.R.C. (1985), c. C-44\"\n")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Entreprise.csv", "﻿" + ent_head + "".join(rows))
        z.writestr("Nom.csv", "﻿" + nom)
        z.writestr("DomaineValeur.csv", "﻿" + dom)
        z.writestr("Etablissements.csv", "﻿NEQ\n")
    return out.getvalue()


QC = qc_zip(
    [("1140030355", "", "024", "IM", "CIE", "1997-07-17", "1994-01-05", "N", "2707, CAZENEUVE",
      "SAINT-LAURENT (QUÉBEC)", "H4R1Z7"),
     ("2240000001", "", "", "IM", "IND", "", "", "N", "1 rue Privée", "Montréal (Québec)", "H1H1H1"),
     ("1140000002", "O", "104", "RD", "CIE", "2015-05-05", "1980-01-01", "O", "", "", ""),
     ("1140000003", "", "024", "RO", "CIE", "2012-03-03", "1990-01-01", "N", "1 rue", "Québec", "G1G 1G1")],
    [("1140030355", "9000-0019 QUÉBEC INC.", "", "A", "M", "1994-01-06", "2001-01-01"),
     ("1140030355", "EXEMPLE INC.", "EXAMPLE INC.", "V", "M", "2001-01-01", ""),
     ("1140030355", "BOUTIQUE EXEMPLE", "", "V", "A", "2005-01-01", ""),
     ("1140000002", "FEDERAL LTD", "", "V", "N", "1980-01-01", ""),
     ("1140000003", "ANCIENNE INC.", "", "A", "M", "1990-01-01", "2012-03-03"),
     ("2240000001", "JEAN TREMBLAY", "", "V", "N", "2000-01-01", "")])


def test_quebec_records_and_people_never_read():
    kept, why = mapped(QUEBEC, QC)
    assert why == ["an individual enterprise, partnership or group of persons (people)"]
    assert "TREMBLAY" not in repr(kept) and "Privée" not in repr(kept)
    company, federal, gone = kept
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


def test_quebec_locates_its_zip():
    key, url = qc_locate(Catalogue([
        {"name": "Guide", "format": "PDF", "url": "https://www.donneesquebec.ca/recherche/dataset/x/resource/g/download/guide.pdf"},
        {"name": "Jeu de données", "format": "ZIP", "last_modified": "2026-12-15T23:40:00",
         "url": "https://www.donneesquebec.ca/recherche/dataset/x/resource/z/download/jeudonnees.zip"}]))
    assert key == "2026-12-15" and url.endswith("/jeudonnees.zip")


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


def test_colombia_never_asks_for_people():
    query = parse_qs(urlparse(CO_URL).query)
    select = query["$select"][0].split(",")
    for column in ("representante_legal", "num_identificacion_representante_legal", "primer_nombre",
                   "primer_apellido", "numero_identificacion"):
        assert column not in select
    assert query["$where"] == ["codigo_categoria_matricula='01'"] and query["$order"][0].startswith("nit")
