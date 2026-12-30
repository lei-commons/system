"""Batch 11 (2026-12-23), on trial: Statistics Canada's Open Database of Businesses (ca-statcan-odbus), owner-supplied.
The files here are synthetic, in the layout data-downloads' tools/clean_odbus.py writes."""

import io
import tarfile

from lc_core.directory_id import mint
from lc_core.licence import _sources, records
from lc_core.status import default
from lc_ingest.bulk_batch11 import ODBUS
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES


def bundle(files: dict) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


HEAD = "idx,name,alt_name,province,city,address,postal_code,status,naics,provider\n"
ROWS = (
    '0a1b2c3d4e5f60718293,EXAMPLE HOLDINGS LTD.,Example Café,BC,Vancouver,100 Main St,V6B 1A1,Active,722511,'
    'City of Vancouver\n'
    '0a1b2c3d4e5f60718294,"Prairie Co-op Association",,AB,Edmonton,,,Pending,81,City of Edmonton\n'
    '0a1b2c3d4e5f60718295,Northern Supply Inc,,,Yellowknife,,,,,Government of Northwest Territories\n'
    '0a1b2c3d4e5f6071829x,Broken Id Inc,,ON,Toronto,,,,,City of Toronto\n'
)


def mapped():
    kept, why = [], []
    data = bundle({"odbus/register/2023-11-28/entities-01.csv": HEAD + ROWS, "odbus/manifest.csv": "path,rows\n"})
    for row in ODBUS.read(io.BytesIO(data)):
        try:
            kept.append(ODBUS.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


def test_registered_as_an_owner_supplied_source():
    assert PROFILES["ca-statcan-odbus"] is ODBUS
    assert ODBUS.extension == ".tar.gz" and ODBUS.file_url == "" and ODBUS.tidy and ODBUS.fetch and ODBUS.locate
    source = next(s for s in _sources() if s["id"] == "ca-statcan-odbus")
    assert source["pipeline"]["stage"] == "production" and source["pipeline"]["job"] == ODBUS.job
    assert source["url"].startswith("https://www150.statcan.gc.ca/")
    licence = records()["ca-statcan-odbus"]
    assert licence["class"] == "open-attribution" and "Open Database of Businesses" in licence["attribution_text"]


def test_records_are_minted_under_the_lei_commons_scheme_and_labelled():
    kept, why = mapped()
    assert len(kept) == 4 and not why  # the cleaner, not the mapper, refuses mangled IDs (20 characters here)
    first = kept[0]
    assert first["directoryId"] == mint("CA", "CA-ODBUS", "0a1b2c3d4e5f60718293")
    assert first["registrationAuthority"] == "CA-ODBUS" and first["registrationNumber"] == "0a1b2c3d4e5f60718293"
    assert first["legalJurisdiction"] == "CA-BC" and first["otherNames"] == ["Example Café"]
    assert first["legalAddress"] == {"addressLines": ["100 Main St"], "city": "Vancouver", "region": "BC",
                                     "postalCode": "V6B 1A1", "country": "CA"}
    assert first["industryCodes"] == ["722511"] and first["labels"] == ["as-of:2023-11", "provider:City of Vancouver"]
    assert kept[1]["legalJurisdiction"] == "CA-AB" and kept[1]["industryCodes"] == ["81"]
    assert kept[2]["legalJurisdiction"] == "CA" and kept[2].get("legalStatus") is None
    assert kept[2]["legalAddress"] == {"city": "Yellowknife", "country": "CA"}


def test_a_licence_status_is_never_read_as_more_than_it_says():
    status = default()
    assert status.category("ca-statcan-odbus", "Active") == ("active", True)
    assert status.category("ca-statcan-odbus", "Pending") == ("unknown", True)
    assert status.category("ca-statcan-odbus", "Not Active") == ("unknown", True)


def test_pt_rco_is_disabled():
    source = next(s for s in _sources() if s["id"] == "pt-rco")
    assert source["status"] == "disabled" and "pipeline" not in source
