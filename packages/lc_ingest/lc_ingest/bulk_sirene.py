"""France: INSEE's SIRENE register, legal units (fr-insee-sirene), on trial first (docs/source-trials.md).

The monthly stock of legal units ("StockUniteLegale", data.gouv.fr, Licence Ouverte 2.0) is read in its Parquet
form, and only these columns: SIREN, diffusion status, creation date, acronym, name, legal category, main activity
(with its nomenclature), administrative state and the start date of the current period. The person columns
(sex, first names, surname, usage name, pseudonym) are never read: Parquet lets the reader ask for named columns
only. Individual entrepreneurs (legal category 1xxx: a person) and units whose diffusion is partial (a person who
asked not to be listed) are skipped at the first step. INSEE says CSV ends in the second half of 2027, so Parquet
is the lasting format.

GLEIF's code for SIRENE is RA000189 and French LEIs are filed under it with their SIREN, so a company with an LEI
mints the same directory ID here and merges. The register has no address in the legal-units file (addresses are in
the establishments stock, a later step).
"""

from __future__ import annotations

import re
from datetime import date, datetime

from lc_core.directory_id import mint

from .bulk import Profile, _clean
from .gleif import Skip

SIRENE_DATASET = "https://www.data.gouv.fr/api/1/datasets/base-sirene-des-entreprises-et-de-leurs-etablissements-siren-siret/"
STOCK_TITLE = re.compile(r"^sirene\s*:\s*fichier stockunitelegale\s*-.*\(format parquet\)\s*$", re.I)
STOCK_DAY = re.compile(r"/(\d{8})-\d{6}/[^/]+\.parquet$")

REQUIRED = ("siren", "denominationUniteLegale", "categorieJuridiqueUniteLegale", "etatAdministratifUniteLegale")
OPTIONAL = ("statutDiffusionUniteLegale", "dateCreationUniteLegale", "sigleUniteLegale",
            "activitePrincipaleUniteLegale", "nomenclatureActivitePrincipaleUniteLegale", "dateDebut")

# INSEE legal categories (level III) seen most often; any other is named by its code.
FORMS = {
    "5499": "Société à responsabilité limitée (SARL)", "5498": "SARL unipersonnelle",
    "5710": "Société par actions simplifiée (SAS)", "5720": "Société par actions simplifiée à associé unique (SASU)",
    "5599": "Société anonyme à conseil d'administration", "5699": "Société anonyme à directoire",
    "5202": "Société en nom collectif", "6540": "Société civile immobilière", "6599": "Autre société civile",
    "9210": "Association non déclarée", "9220": "Association déclarée", "9300": "Fondation",
    "7210": "Commune et commune nouvelle",
}
STATES = {"A": "Active", "C": "Cessée"}


def sirene_locate(gateway):
    """The newest monthly legal-units stock in Parquet: (key, e.g. stockunitelegale-20261201, and its URL)."""
    resources = gateway.get_json(SIRENE_DATASET)["resources"]
    files = []
    for r in resources:
        url = r.get("url") or ""
        m = STOCK_DAY.search(url)
        if STOCK_TITLE.match((r.get("title") or "").strip()) and m and url.startswith("https://"):
            files.append((m.group(1), url))
    if not files:
        raise ValueError(f"no monthly StockUniteLegale Parquet file in the dataset ({len(resources)} resources)")
    day, url = max(files)
    return f"stockunitelegale-{day}", url


def _text(value) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()[:10]
    return _clean(value)


def sirene_read(binary_file):
    """Rows of the legal-units Parquet file, only the named columns; the person columns are never read."""
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(binary_file)
    names = set(pf.schema_arrow.names)
    missing = [c for c in REQUIRED if c not in names]
    if missing:  # names only, never a value
        raise ValueError(f"the StockUniteLegale file has {sorted(names)[:60]}, and no column for {missing}")
    columns = [c for c in REQUIRED + OPTIONAL if c in names]
    for batch in pf.iter_batches(batch_size=50_000, columns=columns):
        for row in batch.to_pylist():
            yield {k: _text(v) for k, v in row.items()}


def sirene_date(value, today: date = None) -> str | None:
    """A date INSEE gives, or None for one that can't be right: before 1600 or after today (1,102 creation dates
    in the future and 23 before 1600 in the first trial)."""
    value = _clean(value)[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    return value if "1600-01-01" <= value <= (today or date.today()).isoformat() else None


def sirene_record(row: dict) -> dict:
    category = _clean(row.get("categorieJuridiqueUniteLegale"))
    if category.startswith("1"):
        raise Skip("individual entrepreneur (a person)")
    if _clean(row.get("statutDiffusionUniteLegale")).upper() == "P":
        raise Skip("partial diffusion (the unit asked not to be listed)")
    siren, name = _clean(row.get("siren")), _clean(row.get("denominationUniteLegale"))
    if not re.fullmatch(r"\d{9}", siren) or not name:
        raise Skip("no number or name")
    state = _clean(row.get("etatAdministratifUniteLegale")).upper()
    acronym = _clean(row.get("sigleUniteLegale"))
    activity = _clean(row.get("activitePrincipaleUniteLegale"))
    return {
        "directoryId": mint("FR", "RA000189", siren),
        "legalName": name,
        "otherNames": [acronym] if acronym and acronym != name else [],
        "legalForm": FORMS.get(category) or (f"Catégorie juridique INSEE {category}" if category else None),
        "legalJurisdiction": "FR",
        "registrationAuthority": "FR-SIRENE",
        "registrationNumber": siren,
        "legalStatus": STATES.get(state, state) or None,
        "incorporationDate": sirene_date(row.get("dateCreationUniteLegale")),
        "dissolutionDate": sirene_date(row.get("dateDebut")) if state == "C" else None,
        "industryCodes": [activity] if activity else [],
        "recordMode": "mirror",
    }


FRANCE_SIRENE = Profile(
    source="fr-insee-sirene", job="ingest-fr-sirene", store="fr-sirene", filename="fr-sirene-stockunitelegale",
    extension=".parquet", file_url="", guard_names=True, ra="RA000189", read=sirene_read, mapper=sirene_record,
    locate=sirene_locate)

SIRENE = (FRANCE_SIRENE,)
