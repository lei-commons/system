"""Florida (Department of State, Division of Corporations, "Sunbiz"; owner approved the source 2026-11-28 and, on
2026-12-24, reading it over SFTP with the public login the Division gives on its download page, entered by the owner
on the admin page and kept in Secret Manager, never in a repository), on trial first (docs/source-trials.md).

The Division publishes its corporate data only over SFTP (sftp.floridados.gov), as fixed-width text files: a
quarterly file of every corporation, LLC, limited partnership, non-profit and trust on the register (cordata.zip,
in doc/quarterly/cor/ under the login directory), and daily files of the day's filings. The gateway logs in and
reads (conduct_proxy.sftp, config/egress-allowlist.yaml sftp_hosts); this job asks for sftp:// targets through
the gateway like any other and never holds the login. Until the owner has set it, the gateway refuses with
``sftp-credential-missing`` and the run waits (ingest_bulk.job: not a failed trial day). The trial reads the quarterly file: each run lists the
directory and processes a publication once, keyed by the file's modification date.

Record layout (https://dos.sunbiz.org/data-definitions/cor.html, 1,440 characters a record): only the entity's own
fields are read: number, name, status, filing type, principal address, file date and state or country of
incorporation. The mailing address, the registered agent (name and address) and the six officers (titles, names and
addresses) are never read: their columns are never even sliced. The FEI number (federal employer number) isn't
kept in the trial.

Kept: domestic and foreign profit and non-profit corporations, LLCs and limited partnerships, and non-profit
registrations. Dropped: designations of a registered agent (AGENT: not an entity), declarations of trust (TRUST:
often a family's, named after people) and any filing type the layout doesn't list (counted by code). Fictitious
names (sole traders' trade names) are a separate file, never read. Names holding an email address or a phone
number are dropped (guard_names). Minted under US-FL-DOS with the document number; no GLEIF code for the Division is
confirmed in the repository, so records don't merge with LEI records by guess.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import date, datetime, timezone

from lc_core.directory_id import mint
from lc_core.fetch import Denied

from .bulk import Profile, _clean
from .bulk_batch3 import _address
from .gleif import Skip

FL_HOST = "sftp.floridados.gov"
FL_DIR = f"sftp://{FL_HOST}/doc/quarterly/cor/"
FL_FILE = "cordata.zip"
FL_RECORD = 1440

# (name, start, length), 1-based as the layout gives them. Officers (669-1436), the registered agent (545-668) and
# the mailing address (347-472) are deliberately absent.
FL_FIELDS = (
    ("number", 1, 12), ("name", 13, 192), ("status", 205, 1), ("type", 206, 15),
    ("address1", 221, 42), ("address2", 263, 42), ("city", 305, 28), ("state", 333, 2), ("zip", 335, 10),
    ("country", 345, 2), ("fileDate", 473, 8), ("stateCountry", 504, 2),
)
FL_SLICES = tuple((name, start - 1, start - 1 + length) for name, start, length in FL_FIELDS)

FL_FORMS = {  # filing type -> (legal form, foreign)
    "DOMP": ("Domestic profit corporation", False),
    "DOMNP": ("Domestic non-profit corporation", False),
    "FORP": ("Foreign profit corporation", True),
    "FORNP": ("Foreign non-profit corporation", True),
    "DOMLP": ("Domestic limited partnership", False),
    "FORLP": ("Foreign limited partnership", True),
    "FLAL": ("Florida limited liability company", False),
    "FORL": ("Foreign limited liability company", True),
    "NPREG": ("Non-profit registration", False),
}
FL_DROPPED = {"AGENT": "a designation of registered agent (not an entity)",
              "TRUST": "a declaration of trust (often a family's, named after people)"}
FL_STATUS = {"A": "Active", "I": "Inactive"}
US_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK "
    "OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR VI GU AS MP".split())
FL_NUMBER = re.compile(r"[A-Z0-9]{1,12}")


def fl_locate(gateway):
    """The quarterly corporate file's place and publication: the directory is listed each run."""
    try:
        entries = gateway.get_json(FL_DIR)
    except Denied as exc:
        if exc.rule == "bad-url":  # a gateway from before sftp_hosts: its deploy is still under way, so wait
            raise Denied(exc.status, "sftp-not-served", "the gateway doesn't serve sftp:// yet (its deploy may still be "
                                                        "under way)") from exc
        raise
    names = sorted(e.get("name", "") for e in entries if isinstance(e, dict) and not e.get("dir"))
    found = [e for e in entries if isinstance(e, dict) and str(e.get("name", "")).lower() == FL_FILE]
    if not found:
        raise ValueError(f"{FL_FILE} isn't in {FL_DIR}; the directory has {', '.join(names) or 'no files'}")
    mtime = found[0].get("mtime")
    if not isinstance(mtime, (int, float)):
        raise ValueError(f"{FL_FILE} has no modification time in the listing")
    key = datetime.fromtimestamp(mtime, timezone.utc).strftime("%Y-%m-%d")
    return key, FL_DIR + found[0]["name"]


def _fields(line: str) -> dict:
    return {name: line[a:b].strip() for name, a, b in FL_SLICES}


def _lines(binary, encoding="cp1252"):
    """Fixed-width records, one a line. cp1252 never fails on a byte the layout doesn't expect (undefined bytes are
    replaced), so one odd character can't stop the run."""
    for line in io.TextIOWrapper(binary, encoding=encoding, errors="replace", newline=""):
        line = line.rstrip("\r\n")
        if line.strip():
            yield line


def fl_read(binary_file):
    """Every record in the ZIP: each text member in name order (the quarterly file comes in several parts); a member
    that is itself a ZIP is opened in turn."""
    with zipfile.ZipFile(binary_file) as z:
        for info in sorted(z.infolist(), key=lambda i: i.filename):
            if info.is_dir():
                continue
            with z.open(info) as member:
                if info.filename.lower().endswith(".zip"):
                    with zipfile.ZipFile(member) as inner:
                        for sub in sorted(inner.infolist(), key=lambda i: i.filename):
                            if not sub.is_dir():
                                with inner.open(sub) as part:
                                    yield from map(_fields, _lines(part))
                else:
                    yield from map(_fields, _lines(member))


def _date(value: str) -> str | None:
    """The layout's dates are 8 digits, MMDDYYYY (YYYYMMDD read too); one that can't be right is left out."""
    if not re.fullmatch(r"\d{8}", value or ""):
        return None
    for fmt in ("%m%d%Y", "%Y%m%d"):
        try:
            d = datetime.strptime(value, fmt).date()
        except ValueError:
            continue
        if date(1800, 1, 1) <= d <= date.today():
            return d.isoformat()
    return None


def fl_record(row: dict) -> dict:
    kind = _clean(row.get("type")).upper()
    if kind in FL_DROPPED:
        raise Skip(FL_DROPPED[kind])
    if kind not in FL_FORMS:
        raise Skip(f"filing type {kind or '(blank)'} not kept")
    number, name = _clean(row.get("number")).upper(), _clean(row.get("name"))
    if not FL_NUMBER.fullmatch(number) or not name:
        raise Skip("no number or name")
    form, foreign = FL_FORMS[kind]
    home = _clean(row.get("stateCountry")).upper()
    status = _clean(row.get("status")).upper()
    state, country = _clean(row.get("state")).upper(), _clean(row.get("country")).upper()
    country = country if re.fullmatch(r"[A-Z]{2}", country) else ("US" if state in US_STATES else "")
    lines = [x for x in (_clean(row.get("address1")), _clean(row.get("address2"))) if x]
    city = _clean(row.get("city")).upper()
    return {
        "directoryId": mint("US", "US-FL-DOS", number),
        "legalName": name,
        "legalForm": form,
        # A foreign entity is registered in Florida to do business there; its home is the layout's state or country.
        "legalJurisdiction": (f"US-{home}" if home in US_STATES else None) if foreign else "US-FL",
        "registrationAuthority": "US-FL-DOS",
        "registrationNumber": number,
        "legalStatus": FL_STATUS.get(status, status or None),
        # A foreign entity's file date is its authority to do business in Florida, not its incorporation.
        "incorporationDate": None if foreign else _date(_clean(row.get("fileDate"))),
        "legalAddress": _address(addressLines=lines, city=city, region=state if country == "US" else "",
                                 postalCode=_clean(row.get("zip")), country=country) if lines or city else None,
        "recordMode": "mirror",
    }


FLORIDA = Profile(
    source="us-fl-dos", job="ingest-us-fl", store="us-fl-dos", filename="us-fl-cordata", extension=".zip",
    file_url="", ra="US-FL-DOS", guard_names=True, read=fl_read, mapper=fl_record, locate=fl_locate)

FLORIDA_PROFILES = (FLORIDA,)
