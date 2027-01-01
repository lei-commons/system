"""France's SIRENE legal units (data.gouv.fr, Licence Ouverte 2.0), on trial. The Parquet file is synthetic, with
INSEE's column names; person columns are present in it and must never be read."""

import io
from datetime import date

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from lc_core.directory_id import mint
from lc_ingest.bulk_sirene import FRANCE_SIRENE, sirene_locate, sirene_read
from lc_ingest.filecheck import BadFile, check
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES

ROWS = {
    "siren": ["552032534", "123456789", "987654321", "111222333", "444555666"],
    "statutDiffusionUniteLegale": ["O", "O", "P", "O", "O"],
    "dateCreationUniteLegale": [date(1955, 1, 1), date(2010, 3, 4), None, date(2001, 1, 1), date(1999, 9, 9)],
    "sigleUniteLegale": ["", "ACME", None, None, None],
    "denominationUniteLegale": ["DANONE", "ACME FRANCE", None, None, "ASSOCIATION DES AMIS"],
    "categorieJuridiqueUniteLegale": ["5599", "5710", "1000", "1000", "9220"],
    "activitePrincipaleUniteLegale": ["70.10Z", "62.01Z", "47.11B", "10.71C", "94.99Z"],
    "etatAdministratifUniteLegale": ["A", "C", "A", "A", "A"],
    "dateDebut": [date(2008, 1, 1), date(2020, 6, 30), None, None, None],
    # person columns: in INSEE's file, never read by lc_ingest
    "sexeUniteLegale": [None, None, "F", "M", None],
    "prenom1UniteLegale": [None, None, "MARIE", "JEAN", None],
    "nomUniteLegale": [None, None, "DUPONT", "MARTIN", None],
}


def parquet(rows=ROWS) -> io.BytesIO:
    out = io.BytesIO()
    pq.write_table(pa.table(rows), out)
    out.seek(0)
    return out


def mapped(f):
    kept, why = [], []
    for row in FRANCE_SIRENE.read(f):
        try:
            kept.append(FRANCE_SIRENE.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


def test_the_person_columns_are_never_read():
    for row in sirene_read(parquet()):
        assert not {"sexeUniteLegale", "prenom1UniteLegale", "nomUniteLegale"} & set(row)


def test_legal_units_are_kept_and_people_skipped_first():
    kept, why = mapped(parquet())
    assert [r["registrationNumber"] for r in kept] == ["552032534", "123456789", "444555666"]
    assert why.count("individual entrepreneur (a person)") == 2  # the opted-out one is a person too: skipped first
    assert PROFILES["fr-insee-sirene"] is FRANCE_SIRENE


def test_a_company_maps_to_a_record_and_a_ceased_one_carries_its_date():
    (danone, acme, assoc), _ = mapped(parquet())
    assert danone["directoryId"] == mint("FR", "RA000189", "552032534")
    assert danone["legalForm"] == "Société anonyme à conseil d'administration" and danone["legalStatus"] == "Active"
    assert danone["incorporationDate"] == "1955-01-01" and danone["industryCodes"] == ["70.10Z"]
    assert "dissolutionDate" not in danone and "otherNames" not in danone
    assert acme["legalStatus"] == "Cessée" and acme["dissolutionDate"] == "2020-06-30" and acme["otherNames"] == ["ACME"]
    assert assoc["legalForm"] == "Association déclarée"


def test_a_partial_diffusion_legal_unit_is_skipped():
    rows = {k: v[:1] for k, v in ROWS.items()}
    rows["statutDiffusionUniteLegale"] = ["P"]
    _, why = mapped(parquet(rows))
    assert why == ["partial diffusion (the unit asked not to be listed)"]


def test_a_file_without_the_columns_names_them_never_values():
    with pytest.raises(ValueError, match=r"has \['other', 'siren'\], and no column for"):
        list(sirene_read(parquet({"siren": ["1"], "other": ["SECRET"]})))


def test_locate_takes_the_newest_monthly_parquet_stock(monkeypatch):
    base = "https://static.data.gouv.fr/resources/base-sirene-des-entreprises-et-de-leurs-etablissements-siren-siret/"

    class Gateway:
        def get_json(self, url):
            return {"resources": [
                {"title": "Sirene : Fichier StockUniteLegale - 01 novembre 2026 (format parquet)",
                 "url": base + "20261101-075000/stock-stockunitelegale-parquet.parquet"},
                {"title": "Sirene : Fichier StockUniteLegale - 01 décembre 2026 (format parquet)",
                 "url": base + "20261201-075253/stock-stockunitelegale-parquet.parquet"},
                {"title": "Sirene : Fichier StockUniteLegale - 01 décembre 2026",
                 "url": base + "20261201-074150/stock-stockunitelegale-csv.zip"},
                {"title": "Sirene : Fichier StockUniteLegaleHistorique - 01 décembre 2026 (format parquet)",
                 "url": base + "20261201-075430/stock-stockunitelegalehistorique-parquet.parquet"}]}

    assert sirene_locate(Gateway()) == ("stockunitelegale-20261201",
                                        base + "20261201-075253/stock-stockunitelegale-parquet.parquet")


def test_a_parquet_download_cut_short_is_a_bad_file(tmp_path):
    good = tmp_path / "x.parquet"
    good.write_bytes(parquet().getvalue())
    check(str(good))
    cut = tmp_path / "y.parquet"
    cut.write_bytes(parquet().getvalue()[:-10])
    with pytest.raises(BadFile):
        check(str(cut))


def test_dates_that_cannot_be_right_are_left_out():
    from lc_ingest.bulk_sirene import sirene_date

    today = date(2026, 12, 6)
    assert sirene_date("1955-01-01", today) == "1955-01-01"
    assert sirene_date("1000-01-01", today) is None and sirene_date("2027-05-01", today) is None
    assert sirene_date("", today) is None and sirene_date("1955", today) is None


class _Catalogue:
    def __init__(self, resources):
        self.resources = resources

    def get_json(self, url):
        return {"resources": self.resources}


def test_locate_reads_a_stock_whose_address_has_no_dated_folder():
    # 2027-01-01: no resource matched the old title-and-dated-folder form, and the day failed on every try.
    stable = "https://static.data.gouv.fr/resources/sirene/StockUniteLegale_utf8.parquet"
    found = sirene_locate(_Catalogue([
        {"title": "Sirene : Fichier StockUniteLegale du 01 janvier 2027", "url": stable},
        {"title": "Sirene : Fichier StockUniteLegaleHistorique du 01 janvier 2027",
         "url": "https://static.data.gouv.fr/resources/sirene/StockUniteLegaleHistorique_utf8.parquet"},
        {"title": "Sirene : Fichier StockUniteLegale du 01 janvier 2027",
         "url": "https://static.data.gouv.fr/resources/sirene/StockUniteLegale_utf8.zip"}]))
    assert found == ("stockunitelegale-20270101", stable)


def test_locate_takes_the_day_from_the_catalogue_when_the_title_has_none():
    url = "https://static.data.gouv.fr/resources/sirene/stock-unite-legale"
    found = sirene_locate(_Catalogue([
        {"title": "Fichier Stock Unité Légale (format Parquet)", "url": url, "last_modified": "2027-01-01T07:52:53"},
        {"title": "Fichier Stock Unité Légale (format Parquet) - documentation",
         "url": "https://static.data.gouv.fr/resources/sirene/description.pdf", "last_modified": "2027-01-02T00:00:00"}]))
    assert found == ("stockunitelegale-20270101", url)


def test_locate_says_which_titles_it_saw_when_nothing_matches():
    with pytest.raises(ValueError, match=r"2 resources; titles naming UniteLegale: \['Sirene : Fichier StockUniteLegale"):
        sirene_locate(_Catalogue([
            {"title": "Sirene : Fichier StockUniteLegale - 01 janvier 2027", "url": "https://x.example/a.zip"},
            {"title": "Sirene : Fichier StockEtablissement - 01 janvier 2027", "url": "https://x.example/b.zip"}]))
