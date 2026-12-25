"""Florida's Division of Corporations (Sunbiz), on trial: the quarterly corporate file, fixed width, read over SFTP
by the gateway. Every input is synthetic, in the published layout (https://dos.sunbiz.org/data-definitions/cor.html)."""

import io
import zipfile
from datetime import date

import pytest
from lc_core.directory_id import mint
from lc_core.fetch import Denied
from lc_core.licence import records
from lc_core.status import default
from lc_ingest.bulk_florida import FL_DIR, FL_RECORD, FLORIDA, fl_locate
from lc_ingest.gleif import Skip
from lc_ingest.profiles import PROFILES
from ingest_bulk.job import find_for

# (start, length) in the layout, 1-based
LAYOUT = {
    "number": (1, 12), "name": (13, 192), "status": (205, 1), "type": (206, 15), "address1": (221, 42),
    "address2": (263, 42), "city": (305, 28), "state": (333, 2), "zip": (335, 10), "country": (345, 2),
    "mail1": (347, 42), "mailCity": (431, 28), "fileDate": (473, 8), "fei": (481, 14), "stateCountry": (504, 2),
    "agentName": (545, 42), "agentAddress": (588, 42), "officer1Title": (669, 4), "officer1Type": (673, 1),
    "officer1Name": (674, 42), "officer1Address": (716, 42), "officer6Name": (1314, 42),
}


def line(**values) -> str:
    out = [" "] * FL_RECORD
    for field, value in values.items():
        start, length = LAYOUT[field]
        text = str(value)[:length].ljust(length)
        out[start - 1:start - 1 + length] = list(text)
    return "".join(out)


def company(**over):
    base = dict(number="P12000012345", name="SUNSHINE WIDGETS, INC.", status="A", type="DOMP",
                address1="100 MAIN ST", address2="SUITE 2", city="MIAMI", state="FL", zip="33101", country="US",
                mail1="PO BOX 1 JANE DOE", mailCity="TAMPA", fileDate="02152012", fei="12-3456789",
                agentName="DOE, JANE", agentAddress="5 HOME LANE", officer1Title="P", officer1Type="P",
                officer1Name="DOE, JANE", officer1Address="5 HOME LANE", officer6Name="ROE, RICHARD")
    base.update(over)
    return line(**base)


def zipped(members: dict) -> io.BytesIO:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, lines in members.items():
            z.writestr(name, "\r\n".join(lines).encode("cp1252") + b"\r\n")
    out.seek(0)
    return out


def mapped(rows):
    kept, why = [], []
    for row in rows:
        try:
            kept.append(FLORIDA.record(row))
        except Skip as exc:
            why.append(str(exc))
    return kept, why


def test_registered_with_a_provider_terms_licence_record():
    assert PROFILES["us-fl-dos"] is FLORIDA
    licence = records()["us-fl-dos"]
    assert licence["class"] == "provider-terms" and licence["stated"] is False
    assert "Division of Corporations" in licence["attribution_text"]


def test_maps_the_entity_and_never_reads_officers_agent_or_mail():
    rows = list(FLORIDA.read(zipped({"cordata0.txt": [company()]})))
    assert set(rows[0]) == {"number", "name", "status", "type", "address1", "address2", "city", "state", "zip",
                            "country", "fileDate", "stateCountry"}
    (record,), _ = mapped(rows)
    assert record["directoryId"] == mint("US", "US-FL-DOS", "P12000012345")
    assert record["legalName"] == "SUNSHINE WIDGETS, INC." and record["legalForm"] == "Domestic profit corporation"
    assert record["legalJurisdiction"] == "US-FL" and record["registrationAuthority"] == "US-FL-DOS"
    assert record["legalStatus"] == "Active" and record["incorporationDate"] == "2012-02-15"
    assert record["legalAddress"] == {"addressLines": ["100 MAIN ST", "SUITE 2"], "city": "MIAMI", "region": "FL",
                                      "postalCode": "33101", "country": "US"}
    text = repr(record)
    for never in ("DOE", "ROE", "HOME LANE", "PO BOX", "TAMPA", "12-3456789"):
        assert never not in text


def test_every_part_of_the_quarterly_file_is_read_in_order():
    data = zipped({"cordata1.txt": [company(number="L1")], "cordata0.txt": [company(number="P0"), ""]})
    assert [r["number"] for r in FLORIDA.read(data)] == ["P0", "L1"]


def test_a_zip_of_zips_is_read_too():
    inner = zipped({"cordata0.txt": [company(number="N9")]}).getvalue()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("cordata0.zip", inner)
    out.seek(0)
    assert [r["number"] for r in FLORIDA.read(out)] == ["N9"]


@pytest.mark.parametrize("kind, form", [
    ("DOMNP", "Domestic non-profit corporation"), ("FLAL", "Florida limited liability company"),
    ("DOMLP", "Domestic limited partnership"), ("NPREG", "Non-profit registration"),
])
def test_domestic_forms(kind, form):
    (record,), _ = mapped([{"number": "N1", "name": "X LLC", "status": "I", "type": kind, "stateCountry": "FL"}])
    assert record["legalForm"] == form and record["legalJurisdiction"] == "US-FL"
    assert record["legalStatus"] == "Inactive"


def test_a_foreign_entity_is_from_its_home_state_and_has_no_incorporation_date():
    (record,), _ = mapped([{"number": "F1", "name": "BIG CO", "status": "A", "type": "FORP", "stateCountry": "DE",
                            "fileDate": "01022003"}])
    assert record["legalJurisdiction"] == "US-DE" and "incorporationDate" not in record
    (other,), _ = mapped([{"number": "F2", "name": "AUSLAND GMBH", "status": "A", "type": "FORL", "stateCountry": "GE"}])
    assert "legalJurisdiction" not in other or other["legalJurisdiction"] == "US-GE"


def test_agents_trusts_and_unknown_types_are_dropped():
    kept, why = mapped([
        {"number": "A1", "name": "DESIGNATION", "status": "A", "type": "AGENT"},
        {"number": "T1", "name": "SMITH FAMILY TRUST", "status": "A", "type": "TRUST"},
        {"number": "Z1", "name": "SOMETHING", "status": "A", "type": "ZZZ"},
        {"number": "", "name": "NO NUMBER INC", "status": "A", "type": "DOMP"},
    ])
    assert kept == []
    assert why == ["a designation of registered agent (not an entity)",
                   "a declaration of trust (often a family's, named after people)", "filing type ZZZ not kept",
                   "no number or name"]


def test_a_name_with_an_email_or_phone_is_dropped():
    _, why = mapped([{"number": "P1", "name": "INFO@EXAMPLE.COM INC", "status": "A", "type": "DOMP"}])
    assert why == ["name holds an email address or phone number"]


def test_dates_that_cant_be_right_are_left_out():
    for value in ("00000000", "13452012", "        ", "02152999"):
        (record,), _ = mapped([{"number": "P1", "name": "X INC", "status": "A", "type": "DOMP", "fileDate": value}])
        assert "incorporationDate" not in record


def test_status_words_are_mapped():
    assert default().category("us-fl-dos", "Active") == ("active", True)
    assert default().category("us-fl-dos", "Inactive") == ("inactive", True)


class Gateway:
    def __init__(self, listing):
        self.listing, self.asked = listing, []

    def get_json(self, target):
        self.asked.append(target)
        return self.listing


def test_locate_lists_the_directory_and_keys_by_the_files_date():
    gw = Gateway([{"name": "corevent.zip", "size": 1, "mtime": 1_790_000_000, "dir": False},
                  {"name": "cordata.zip", "size": 9, "mtime": 1_791_158_400, "dir": False}])
    key, url = fl_locate(gw)
    assert gw.asked == [FL_DIR] and url == FL_DIR + "cordata.zip" and url.startswith("sftp://sftp.floridados.gov/")
    assert key == "2026-10-05"
    find = find_for(FLORIDA, date(2026, 12, 24), code="abc123")
    assert find(gw, {}) == ("2026-10-05 @abc123", FL_DIR + "cordata.zip", "us-fl-cordata-2026-10-05.zip")


def test_locate_names_the_files_it_found_when_the_file_is_missing():
    with pytest.raises(ValueError, match="cordata0.zip, cordata1.zip"):
        fl_locate(Gateway([{"name": "cordata1.zip", "mtime": 1}, {"name": "cordata0.zip", "mtime": 1}]))


# ---- waiting for the owner's credential (owner decision 2026-12-24) ----

class Store:
    def __init__(self):
        self.files = {}

    def read_json(self, name):
        return self.files.get(name)

    def write_json(self, name, data):
        self.files[name] = data


def test_a_run_refused_for_a_missing_credential_waits_and_never_counts_as_a_failed_day():
    from ingest_bulk.job import settle, trial_outcome

    outcome, event = settle("us-fl-dos", "denied", {"rule": "sftp-credential-missing"})
    assert outcome == "waiting" and event["event"] == "waiting-for-credential" and "admin page" in event["why"]
    store = Store()
    for day in ("24", "25", "26", "27"):
        trial_outcome("us-fl-dos", store, outcome, {"rule": "sftp-credential-missing"}, log=lambda e: None,
                      now=f"2026-12-{day}T03:00:00Z", threshold=3)
    assert "invalid" not in (store.files.get("validity.json") or {})
    assert not (store.files.get("validity.json") or {}).get("failedDays")


def test_a_failed_sftp_step_reaches_the_denied_event_with_its_trace():
    from lc_ingest.runner import denied_event

    trace = {"step": "list", "seconds": 300.2, "timeout": 300.0, "lastStep": "sftp open"}
    reason = "list failed after 300 s (timeout 300 s; last completed step: sftp open): TimeoutError"

    class SlowListing:
        def get_json(self, target):
            raise Denied(502, "upstream-error", reason, trace)

    with pytest.raises(Denied) as exc:
        fl_locate(SlowListing())
    assert denied_event(exc.value) == {"event": "denied", "rule": "upstream-error", "reason": reason, **trace}
    assert denied_event(Denied(403, "not-allowed", "no")) == {"event": "denied", "rule": "not-allowed", "reason": "no"}


def test_a_gateway_from_before_sftp_makes_the_run_wait_too():
    from ingest_bulk.job import settle

    class OldGateway:
        def get_json(self, target):
            raise Denied(403, "bad-url", "only http and https URLs with a host are allowed")

    with pytest.raises(Denied) as exc:
        fl_locate(OldGateway())
    assert exc.value.rule == "sftp-not-served"
    assert settle("us-fl-dos", "denied", {"rule": "sftp-not-served"})[0] == "waiting"
    outcome, event = settle("us-fl-dos", "denied", {"rule": "credential-unreadable"})  # before the bootstrap rerun
    assert outcome == "waiting" and event["event"] == "waiting-for-credential-access"


def test_a_refused_login_is_a_real_failure():
    from ingest_bulk.job import settle

    assert settle("us-fl-dos", "denied", {"rule": "sftp-login-refused"}) == ("denied", None)
    assert settle("us-fl-dos", "done", {}) == ("done", None)


@pytest.mark.parametrize("outcome, ended, result", [
    ("done", {}, "ok"), ("already-done", {}, "ok"), ("denied", {"rule": "sftp-login-refused"}, "refused"),
    ("denied", {"rule": "sftp-credential-missing"}, "missing"), ("denied", {"rule": "upstream-error"}, None),
])
def test_the_last_login_is_noted_for_the_admin_page_and_never_a_value(outcome, ended, result):
    from ingest_bulk.job import note_login

    store = Store()
    note_login("us-fl-dos", store, outcome, ended, now="2026-12-24T03:00:00Z", log=lambda e: None)
    if result:
        assert store.files == {"credential.json": {"lastLogin": {"result": result, "at": "2026-12-24T03:00:00Z"}}}
    else:
        assert store.files == {}


def test_a_source_without_a_credential_notes_nothing():
    from ingest_bulk.job import note_login

    store = Store()
    note_login("gleif", store, "done", {}, log=lambda e: None)
    assert store.files == {}
