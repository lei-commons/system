"""Batch 10 (owner approved 2026-12-22), on trial first (docs/source-trials.md).

- Poland (KRS, the National Court Register's open API, api-krs.ms.gov.pl): no bulk file, so the register is read one
  KRS number at a time, through the gateway (at most one request a second). Each run reads the next slice of numbers
  from a cursor kept in the store's manifest (``plan``), and the numbers the court register's daily bulletin
  (Biuletyn) lists as changed since the last run, each asked in register P (entrepreneurs) and, if not there, in
  register S (associations, foundations and other organisations). A number in neither is skipped. Only the entity's
  own data is read: name, legal form, KRS number, the seat's address, website, main activity (PKD) and whether it is
  being wound up. Section 2 (the management board, supervisory board, proxies and partners: names, masked PESEL
  numbers) is never read, nor the entity's email address. Minted under PL-KRS (no GLEIF code for the register is
  confirmed in the repository).
- Germany (OffeneRegister.de, the Open Knowledge Foundation Germany's and OpenCorporates' snapshot of the commercial
  register, CC BY 4.0): one JSON-lines file, retrieved by its makers in 2017-2019 and never updated, so it is fetched
  once (``locate`` gives it a fixed key) and every record is labelled with the day its makers retrieved it
  (``as-of:<date>``). Companies (HRB), associations (VR) and co-operatives (GnR) are kept; from the HRA register only
  limited partnerships whose general partner is a company ("GmbH & Co. KG" and the like). Sole traders (e.K.), general
  and limited partnerships of people, and professional partnerships (PR) are dropped as people's businesses. The
  officers (names, towns, dates) are never read. Minted under DE-HR with OffeneRegister's company number (court code,
  register and number), so a company that moved to another court's register is two records, never a guessed merge.
  The registration number is OffeneRegister's native company number, which starts with the court's name ("Hamburg
  HRB 150148"; the court is kept, as HRB numbers repeat across courts), so its shape varies by court: its schemes
  are declared in config/sources.yaml (number_schemes) for the trial's one-number-shape check.
- Northern Ireland (the Charity Commission for Northern Ireland's register of charities, OGL v3): owner-supplied,
  cleaned by data-downloads' tools/clean_ccni.py (no address, email, telephone or financial column is ever written)
  and read from the bundle in intake/gb-ccni/. Minted under GB-CCNI. The export's company numbers were all 0, so a
  charitable company is not joined to Companies House: it may be listed twice, never merged by guess.
- United Kingdom (Find a Tender, the government's procurement notices as OCDS, OGL v3): each run reads the notices
  updated since the last run and one more window further back in time (``plan``), in pages of 100. Only
  organisations are kept: contracting authorities (buyers, procuring entities, central purchasing bodies, review and
  mediation bodies), and suppliers that carry an identifier from an organisations' register. A party whose
  identifier is a Companies House or charity number is skipped, because it is already in the directory through that
  register. A supplier with no register identifier (only a procurement number, PPON) is skipped, because it may be a
  sole trader. The contact point and the connected persons (``control``) are never read. Minted under the party's
  procurement number (GB-PPON) when it has one, otherwise under its register identifier (GB-NHS, GB-UKPRN, ...).
"""

from __future__ import annotations

import bz2
import json
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from lc_core.directory_id import mint
from lc_core.fetch import Denied, FetchError

from .bulk import Profile, _clean
from .bulk_batch3 import _address
from .gleif import Skip
from .owner_supplied import fetch_for, locate_for, snapshot_read, tidy
from .repair import name_kinds, usable_name


def _event(record: dict) -> None:
    """A counts-only event from inside a fetch (the job's log isn't passed there); Cloud Logging reads stdout."""
    print(json.dumps(record, sort_keys=True), flush=True)


def _settings(source: str) -> dict:
    """The source's ``api`` settings in config/sources.yaml (pipeline.api): how much one run reads."""
    from lc_core.approvals import registry

    for entry in registry():
        if entry.get("id") == source:
            return dict((entry.get("pipeline") or {}).get("api") or {})
    return {}


def _iso(value) -> str | None:
    """'19.07.2001' or '2001-07-19' as an ISO date; anything else None."""
    value = _clean(value)
    m = re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{4})", value)
    if m:
        value = f"{m[3]}-{m[2]}-{m[1]}"
    try:
        return date.fromisoformat(value[:10]).isoformat() if value else None
    except ValueError:
        return None


# ---- Poland: KRS open API ----

KRS_API = "https://api-krs.ms.gov.pl/api/krs/"
KRS_EXTRACT = KRS_API + "OdpisAktualny/{number:010d}?rejestr={register}&format=json"
KRS_BULLETIN = KRS_API + "Biuletyn/{day}"
KRS_REGISTERS = ("P", "S")  # entrepreneurs; associations, foundations and other organisations
KRS_DEFAULTS = {"numbers_per_run": 1500, "bulletin_numbers": 300, "bulletin_days": 3, "top": 1_250_000,
                "max_error_share": 0.2, "max_errors_in_a_row": 10, "progress_every": 100, "minutes": 90}
KRS_COUNTRY = {"POLSKA": "PL"}
# Section 6's parts that name a winding-up, first match wins; their keys are matched by these stems
KRS_PROCEDURES = (("upadlosc", "Upadłość"), ("likwidac", "W likwidacji"), ("rozwiazan", "Rozwiązanie"),
                  ("restruktur", "Postępowanie restrukturyzacyjne"), ("naprawcz", "Postępowanie naprawcze"))
KRS_REGISTERED = "Wpisany do rejestru"
KRS_DELETED = "Wykreślony"


def krs_plan(gateway, manifest: dict, today: date):
    """The next slice: ``numbers_per_run`` KRS numbers from the cursor (back to 1 after ``top``, a new pass), and the
    bulletins of the days since the last one read (at most ``bulletin_days``, yesterday at the latest). The cursor
    moves in the manifest, which the run writes only once the slice is done."""
    cfg = {**KRS_DEFAULTS, **_settings("pl-krs")}
    start = int(manifest.get("krsNext") or 1)
    if start > int(cfg["top"]):
        start = 1
    end = start + int(cfg["numbers_per_run"])
    last = manifest.get("krsBulletin")
    first = date.fromisoformat(last) + timedelta(days=1) if last else today - timedelta(days=1)
    first = max(first, today - timedelta(days=int(cfg["bulletin_days"])))
    days = [(first + timedelta(days=i)).isoformat() for i in range((today - first).days)]
    manifest["krsNext"] = end
    if days:
        manifest["krsBulletin"] = days[-1]
    key = f"krs {start}-{end - 1}" + (f" bulletins {days[0]}..{days[-1]}" if days else "")
    return key, f"krs:{start}:{end}:{','.join(days)}"


def _krs_numbers(value) -> list:
    """A bulletin's numbers: a JSON list of KRS numbers (strings, without leading zeros)."""
    out = []
    for item in value if isinstance(value, list) else []:
        text = _clean(item)
        if text.isdigit() and 0 < int(text) < 10**10:
            out.append(int(text))
    return out


def _krs_failure(exc) -> str:
    """How a failed answer is counted in the events: the HTTP status, or the gateway's reason (TimeoutError, ...)."""
    if isinstance(exc, Denied):
        return exc.reason or exc.rule
    return str(exc.status) if exc.status else "connection"


def krs_fetch(gateway, url: str, out, clock=time.monotonic) -> int:
    """Ask each number of the slice and of the bulletins, in register P and then S, writing each extract found as one
    JSON line. A number in neither register is counted as missing. One failed answer is counted and the run goes
    on; more than ``max_error_share`` of them, or ``max_errors_in_a_row`` in a row, fails the run (it is then fetched
    again by the runner). Every ``progress_every`` numbers a ``krs-progress`` event gives the counts so far (with the
    failed answers' HTTP statuses), so a slow run shows why. After ``minutes`` the run stops asking and keeps what it
    has (below the job's own time limit, which would lose the whole slice and repeat it): the numbers it didn't reach
    are asked again in the next pass, and the event says how many."""
    cfg = {**KRS_DEFAULTS, **_settings("pl-krs")}
    _, start, end, days = url.split(":", 3)
    numbers = list(range(int(start), int(end)))
    seen = set(numbers)
    stats = Counter()
    statuses = Counter()
    why_missing = Counter()  # per register, how a number wasn't found: "P 404", "S 400", "P no extract"
    from_bulletin = set()
    began = clock()
    bulletin = []
    for day in [d for d in days.split(",") if d]:
        stats["requests"] += 1
        try:
            listed = _krs_numbers(gateway.get_json(KRS_BULLETIN.format(day=day)))
        except (Denied, FetchError) as exc:
            if isinstance(exc, Denied) and exc.rule != "upstream-error":
                raise
            # A bulletin that times out or fails is skipped: its numbers come again in a later pass.
            stats["bulletins failed"] += 1
            statuses[_krs_failure(exc)] += 1
            continue
        stats["bulletin listed"] += len(listed)
        bulletin.extend(listed)
    top_seen = max(bulletin, default=0)
    for n in bulletin:
        if n not in seen and stats["bulletin asked"] < int(cfg["bulletin_numbers"]):
            seen.add(n)
            numbers.append(n)
            from_bulletin.add(n)
            stats["bulletin asked"] += 1
    out.write(b"\n")  # never an empty file (the run's file check refuses one), even if no number is found
    written = 1
    found_count = 0
    in_a_row = 0
    asked = 0
    budget = float(cfg["minutes"]) * 60

    def counts(event: str, **extra) -> dict:
        seconds = max(clock() - began, 1e-9)
        per_number = seconds / max(asked, 1)
        return {"event": event, "source": "pl-krs", "count": asked, "records": found_count, "seconds": round(seconds),
                "total": top_seen, "statuses": {str(k): v for k, v in sorted(statuses.items())},
                "missingWhy": dict(sorted(why_missing.items())),
                "days": round(per_number * max(int(cfg["top"]), top_seen) / 86400, 1),
                "reason": (f"P {stats['found in P']}, S {stats['found in S']}, missing {stats['missing']}, errors "
                           f"{stats['errors']}, requests {stats['requests']}, bulletins failed "
                           f"{stats['bulletins failed']}, bulletin numbers "
                           f"{stats['bulletin listed']} (asked {stats['bulletin asked']}, missing "
                           f"{stats['bulletin missing']}); missing why: "
                           f"{', '.join(f'{k} {v}' for k, v in sorted(why_missing.items())) or 'none'}; failed: "
                           f"{', '.join(f'{k} {v}' for k, v in sorted(statuses.items())) or 'none'}; days: a full "
                           "pass at this run's pace"), **extra}

    for number in numbers:
        if clock() - began > budget:
            _event(counts("krs-sample", slice=len(numbers), notReached=len(numbers) - asked, stoppedBy="minutes"))
            return written
        asked += 1
        found = None
        failed = False
        for register in KRS_REGISTERS:
            stats["requests"] += 1
            try:
                answer = gateway.get_json(KRS_EXTRACT.format(number=number, register=register))
            except (Denied, FetchError) as exc:
                # The gateway's own refusals stop the run; the register's slow or failed answers (the gateway says
                # upstream-error for a timeout or a broken connection) are counted like any failed answer.
                if isinstance(exc, Denied) and exc.rule != "upstream-error":
                    raise
                if isinstance(exc, FetchError) and exc.status in (400, 404):
                    why_missing[f"{register} {exc.status}"] += 1
                    continue  # not in this register
                stats["errors"] += 1
                statuses[_krs_failure(exc)] += 1
                failed = True
                break
            if isinstance(answer, dict) and isinstance(answer.get("odpis"), dict):
                found = answer
                stats[f"found in {register}"] += 1
                break
            # An answer that isn't an extract: counted apart, so a changed answer shape can't pass for "missing"
            why_missing[f"{register} no extract"] += 1
        else:
            stats["missing"] += 1
            if number in from_bulletin:
                stats["bulletin missing"] += 1  # the bulletin lists numbers that exist: these should be found
        in_a_row = in_a_row + 1 if failed else 0
        if found is not None:
            found_count += 1
            line = (json.dumps(found, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            out.write(line)
            written += len(line)
        if in_a_row >= int(cfg["max_errors_in_a_row"]) or \
                stats["errors"] > max(10, float(cfg["max_error_share"]) * len(numbers)):
            _event(counts("krs-failed", slice=len(numbers)))
            raise FetchError(f"KRS: {stats['errors']} failed answers ({in_a_row} in a row) in {asked} numbers")
        if asked % int(cfg["progress_every"]) == 0:
            _event(counts("krs-progress", slice=len(numbers)))
    _event(counts("krs-sample", slice=len(numbers)))
    return written


def krs_read(binary_file):
    for line in binary_file:
        if line.strip():
            yield json.loads(line)


def _krs_status(header: dict, section6: dict) -> str:
    if any(k.lower().startswith("datawykreslenia") and v for k, v in header.items()):
        return KRS_DELETED
    for stem, word in KRS_PROCEDURES:
        if any(stem in k.lower() and v for k, v in (section6 or {}).items()):
            return word
    return KRS_REGISTERED


def pl_record(extract: dict) -> dict:
    odpis = extract.get("odpis") or {}
    header, data = odpis.get("naglowekA") or {}, odpis.get("dane") or {}
    section1 = data.get("dzial1") or {}
    entity = section1.get("danePodmiotu") or {}
    number, name = _clean(header.get("numerKRS")), _clean(entity.get("nazwa"))
    if not re.fullmatch(r"\d{10}", number) or not name:
        raise Skip("no KRS number or name")
    seat = section1.get("siedzibaIAdres") or {}
    address = seat.get("adres") or {}
    street = " ".join(x for x in (_clean(address.get("ulica")), _clean(address.get("nrDomu"))) if x)
    if _clean(address.get("nrLokalu")):
        street += "/" + _clean(address.get("nrLokalu"))
    city = _clean(address.get("miejscowosc")) or _clean((seat.get("siedziba") or {}).get("miejscowosc"))
    country = KRS_COUNTRY.get(_clean(address.get("kraj") or (seat.get("siedziba") or {}).get("kraj")).upper(), "")
    activity = ((data.get("dzial3") or {}).get("przedmiotDzialalnosci") or {}).get("przedmiotPrzewazajacejDzialalnosci")
    codes = [".".join(x for x in (_clean(a.get("kodDzial")), _clean(a.get("kodKlasa")), _clean(a.get("kodPodklasa")))
                      if x) for a in activity or [] if isinstance(a, dict)]
    website = _clean(seat.get("adresStronyInternetowej")).lower()
    earlier = bool(entity.get("daneOWczesniejszejRejestracji"))
    return {
        "directoryId": mint("PL", "PL-KRS", number),
        "legalName": name,
        "legalForm": _clean(entity.get("formaPrawna")) or None,
        "legalJurisdiction": "PL",
        "registrationAuthority": "PL-KRS",
        "registrationNumber": number,
        "legalStatus": _krs_status(header, data.get("dzial6") or {}),
        # The KRS registration date is the incorporation date only for an entity not registered anywhere before 2001.
        "incorporationDate": None if earlier else _iso(header.get("dataRejestracjiWKRS")),
        "legalAddress": _address(addressLines=[street] if street else [], city=city,
                                 postalCode=_clean(address.get("kodPocztowy")), country=country or "PL")
        if street or city else None,
        "website": website or None,
        "industryCodes": [c for c in codes if c],
        "recordMode": "mirror",
    }


POLAND = Profile(
    source="pl-krs", job="ingest-pl-krs", store="pl-krs", filename="pl-krs", extension=".jsonl", file_url="",
    guard_names=True, ra="PL-KRS", read=krs_read, mapper=pl_record, plan=krs_plan, fetch=krs_fetch)


# ---- Germany: OffeneRegister.de (frozen) ----

DE_FILE = "https://daten.offeneregister.de/de_companies_ocdata.jsonl.bz2"
DE_KEY = "snapshot 2017-2019"  # never re-published: processed once
DE_KEEP = {"HRB", "VR", "GnR"}  # companies, associations, co-operatives
DE_CORPORATE_PARTNER = re.compile(r"\b(?:GmbH|gGmbH|AG|UG|SE|KGaA|Stiftung|eG|mbH)\b.*&\s*Co\b", re.I)
DE_FORMS = (  # from the name, first match wins
    (re.compile(r"&\s*Co\.?\s*KGaA\b", re.I), "Kommanditgesellschaft auf Aktien (& Co. KGaA)"),
    (re.compile(r"&\s*Co\.?\s*(?:KG|Kommanditgesellschaft)\b", re.I), "Kommanditgesellschaft (& Co. KG)"),
    (re.compile(r"&\s*Co\.?\s*OHG\b", re.I), "Offene Handelsgesellschaft (& Co. OHG)"),
    (re.compile(r"\bgGmbH\b", re.I), "Gemeinnützige GmbH"),
    (re.compile(r"\bUG\b|Unternehmergesellschaft", re.I), "Unternehmergesellschaft (haftungsbeschränkt)"),
    (re.compile(r"\bGmbH\b|Gesellschaft mit beschränkter Haftung|\bmbH\b", re.I), "Gesellschaft mit beschränkter Haftung"),
    (re.compile(r"\bKGaA\b|Kommanditgesellschaft auf Aktien", re.I), "Kommanditgesellschaft auf Aktien"),
    (re.compile(r"\bSE\b|Societas Europaea", re.I), "Europäische Gesellschaft (SE)"),
    (re.compile(r"\bAG\b|Aktiengesellschaft", re.I), "Aktiengesellschaft"),
)
DE_REGISTERS = {"VR": "Eingetragener Verein", "GnR": "Eingetragene Genossenschaft"}
DE_ADDRESS = re.compile(r"^(?P<street>.*?),\s*(?P<postcode>\d{5})\s+(?P<city>.+?)\.?$")


def de_locate(gateway):
    return DE_KEY, DE_FILE


def de_read(binary_file):
    with bz2.open(binary_file, "rt", encoding="utf-8") as lines:
        for line in lines:
            if line.strip():
                yield json.loads(line)


def _de_form(name: str, register: str) -> str | None:
    if register in DE_REGISTERS:
        return DE_REGISTERS[register]
    for pattern, form in DE_FORMS:
        if pattern.search(name):
            return form
    return None


def de_record(row: dict) -> dict:
    attrs = row.get("all_attributes") or {}
    register, name = _clean(attrs.get("_registerArt")), _clean(row.get("name"))
    number, native = _clean(row.get("company_number")), _clean(attrs.get("native_company_number"))
    if not number or not name:
        raise Skip("no number or name")
    if register == "HRA":
        if not DE_CORPORATE_PARTNER.search(name):
            raise Skip("sole trader or partnership of people (HRA)")
    elif register == "PR":
        raise Skip("professional partnership (PR)")
    elif register not in DE_KEEP:
        raise Skip(f"register not reviewed: {register or 'none'}")
    address = _clean(row.get("registered_address"))
    m = DE_ADDRESS.match(address)
    office = _clean(attrs.get("registered_office"))
    retrieved = _iso(row.get("retrieved_at"))
    return {
        "directoryId": mint("DE", "DE-HR", number),
        "legalName": name,
        "otherNames": [n for n in (_clean(p.get("company_name")) for p in row.get("previous_names") or []
                                   if isinstance(p, dict)) if n and n != name],
        "legalForm": _de_form(name, register),
        "legalJurisdiction": "DE",
        "registrationAuthority": "DE-HR",
        "registrationNumber": native or number,
        "legalStatus": _clean(row.get("current_status")) or None,
        "legalAddress": (_address(addressLines=[m["street"]] if m["street"] else [], city=m["city"],
                                  postalCode=m["postcode"], country="DE") if m
                         else _address(addressLines=[], city=office, country="DE") if office else None),
        # A frozen snapshot: every record says when its makers retrieved it (2017-2019).
        "labels": [f"as-of:{retrieved}"] if retrieved else [],
        "recordMode": "mirror",
    }


GERMANY = Profile(
    source="de-offeneregister", job="ingest-de-or", store="de-offeneregister", filename="de-offeneregister",
    extension=".jsonl.bz2", file_url=DE_FILE, guard_names=True, ra="DE-HR", read=de_read, mapper=de_record,
    locate=de_locate)


# ---- Northern Ireland: the Charity Commission's register (owner-supplied) ----

CCNI_NUMBER = re.compile(r"1\d{5}")
CCNI_FORMS = {  # the type of governing document, as the form it implies
    "Memorandum and Articles": "Charitable company", "Royal Charter": "Royal charter body",
    "Trust Deed or Declaration of Trust": "Charitable trust", "Will": "Charitable trust",
    "Constitution": "Charitable association", "IPS Rules / Community Benefit Society Rules": "Community benefit society",
    "Scheme": "Charity governed by a scheme",
}


def ccni_record(row: dict) -> dict:
    number, name = _clean(row.get("number")), _clean(row.get("name"))
    if not CCNI_NUMBER.fullmatch(number) or not name:
        raise Skip("no charity number or name")
    other = _clean(row.get("other_name"))
    return {
        "directoryId": mint("GB", "GB-CCNI", number),
        "legalName": name,
        "otherNames": [other] if other and other != name else [],
        "legalForm": CCNI_FORMS.get(_clean(row.get("governing_document")), "Charity"),
        "legalJurisdiction": "GB",
        "registrationAuthority": "GB-CCNI",
        "registrationNumber": number,
        "legalStatus": _clean(row.get("status")) or None,
        "incorporationDate": None,  # the date a charity was registered with the Commission, not its founding
        "website": _clean(row.get("website")) or None,
        "recordMode": "mirror",
    }


NI_CHARITIES = Profile(
    source="gb-ccni", job="ingest-gb-ccni", store="gb-ccni", filename="gb-ccni", extension=".tar.gz", file_url="",
    guard_names=True, ra="GB-CCNI", read=snapshot_read("ccni"), mapper=ccni_record,
    locate=locate_for("gb-ccni"), fetch=fetch_for(), tidy=tidy)


# ---- United Kingdom: Find a Tender (OCDS) ----

FTS_API = "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages?limit=100&updatedFrom={start}&updatedTo={end}"
FTS_DEFAULTS = {"backfill_days_per_run": 7, "first_day": "2021-01-01", "max_pages": 400}
FTS_PUBLIC = {"buyer", "procuringEntity", "centralPurchasingBody", "reviewBody", "mediationBody"}
FTS_CARRIED = {"GB-COH": "Companies House", "GB-CHC": "the Charity Commission for England and Wales",
               "GB-SC": "the Scottish Charity Regulator", "GB-NIC": "the Charity Commission for Northern Ireland"}
FTS_REGISTERS = {"GB-NHS", "GB-UKPRN", "GB-EDU", "GB-LAE", "GB-LAS", "GB-LANI", "GB-PLA", "GB-GOR", "GB-MPR"}
FTS_TIME = "%Y-%m-%dT%H:%M:%S"
FTS_STATUS = "Not stated in procurement notices"  # a body named in a 2021 notice may since have been abolished


def _stamp(moment: datetime) -> str:
    return moment.strftime(FTS_TIME)


def fts_plan(gateway, manifest: dict, today: date, now=None):
    """Two windows: the notices updated since the last run (the last day, on the first), and one window of
    ``backfill_days_per_run`` days further back, until ``first_day``. Both edges move in the manifest, which the run
    writes only once both are read."""
    cfg = {**FTS_DEFAULTS, **_settings("gb-find-a-tender")}
    now = (now or datetime.now(timezone.utc)).replace(microsecond=0, tzinfo=None)
    since = datetime.strptime(manifest["ftsSince"], FTS_TIME) if manifest.get("ftsSince") else now - timedelta(days=1)
    windows = [(since, now)]
    until = datetime.strptime(manifest["ftsBackTo"], FTS_TIME) if manifest.get("ftsBackTo") else since
    floor = datetime.fromisoformat(cfg["first_day"])
    if until > floor:
        back = max(floor, until - timedelta(days=int(cfg["backfill_days_per_run"])))
        windows.append((back, until))
        manifest["ftsBackTo"] = _stamp(back)
    manifest["ftsSince"] = _stamp(now)
    key = "fts " + " ".join(f"{_stamp(a)}..{_stamp(b)}" for a, b in windows)
    return key, "fts:" + "|".join(f"{_stamp(a)},{_stamp(b)}" for a, b in windows)


def fts_fetch(gateway, url: str, out) -> int:
    """Every release of each window, one JSON line each, page after page (``links.next``), at most ``max_pages``."""
    cfg = {**FTS_DEFAULTS, **_settings("gb-find-a-tender")}
    out.write(b"\n")  # never an empty file (the run's file check refuses one), even with no notice in the windows
    written, pages, releases = 1, 0, 0
    for window in url.split(":", 1)[1].split("|"):
        start, end = window.split(",")
        target = FTS_API.format(start=start, end=end)
        while target:
            if pages >= int(cfg["max_pages"]):
                raise FetchError(f"Find a Tender: more than {cfg['max_pages']} pages in one run")
            package = gateway.get_json(target)
            pages += 1
            if not isinstance(package, dict) or not isinstance(package.get("releases"), list):
                raise ValueError("a Find a Tender page holds no list of releases")
            for release in package["releases"]:
                line = (json.dumps(release, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                out.write(line)
                written += len(line)
                releases += 1
            target = (package.get("links") or {}).get("next")
    _event({"event": "fts-read", "source": "gb-find-a-tender", "count": releases, "parts": pages})
    return written


def _fts_schemes(party: dict) -> dict:
    out = {}
    for ident in [party.get("identifier") or {}] + list(party.get("additionalIdentifiers") or []):
        scheme, value = _clean((ident or {}).get("scheme")).upper(), _clean((ident or {}).get("id"))
        if scheme and value and scheme not in out:
            out[scheme] = value
    return out


def fts_read(binary_file):
    """Each party once (the newest release's details first; its roles from every release in the run). A party whose
    newest name is unusable (a placeholder such as "1") takes the first usable name another notice gives it: the
    same identifier is the same organisation (the 2026-12-30 trial had one buyer named "1"). Only the fields the
    mapper reads are kept: the contact point and connected persons are dropped here."""
    parties = {}
    for line in binary_file:
        if not line.strip():
            continue
        release = json.loads(line)
        for party in release.get("parties") or []:
            if not isinstance(party, dict):
                continue
            schemes = _fts_schemes(party)
            key = next(iter(schemes.items()), None) or ("party", _clean(party.get("id")) or _clean(party.get("name")))
            key = ("GB-PPON", schemes["GB-PPON"]) if "GB-PPON" in schemes else key
            kept = parties.get(key)
            if kept is None:
                parties[key] = {"name": party.get("name"), "identifier": party.get("identifier"),
                                "additionalIdentifiers": party.get("additionalIdentifiers"),
                                "address": party.get("address"), "roles": list(party.get("roles") or []),
                                "details": {k: (party.get("details") or {}).get(k) for k in ("url", "classifications")}}
            else:
                kept["roles"] = sorted(set(kept["roles"]) | set(party.get("roles") or []))
                name = _clean(party.get("name"))
                if name_kinds(_clean(kept["name"])) and usable_name(name):
                    kept["name"] = name
    yield from parties.values()


def fts_record(party: dict) -> dict:
    schemes, roles = _fts_schemes(party), set(party.get("roles") or [])
    name = _clean(party.get("name"))
    if not name:
        raise Skip("no name")
    carried = next((who for scheme, who in FTS_CARRIED.items() if scheme in schemes), None)
    if carried:
        raise Skip("already in the directory through its register (Companies House or a charity register)")
    if not schemes:
        raise Skip("no organisation identifier")
    public = bool(roles & FTS_PUBLIC)
    registers = [s for s in schemes if s in FTS_REGISTERS]
    if not public and not registers:
        raise Skip("supplier with no register identifier (it may be a sole trader)")
    scheme = "GB-PPON" if "GB-PPON" in schemes else (registers[0] if registers else next(iter(schemes)))
    if not scheme.startswith("GB-"):
        raise Skip("identifier from another country's register")
    address = party.get("address") or {}
    country = _clean(address.get("country")).upper()
    details = party.get("details") or {}
    kinds = [_clean(c.get("description")) for c in details.get("classifications") or []
             if isinstance(c, dict) and _clean(c.get("scheme")) == "UK_CA_TYPE"]
    street = _clean(address.get("streetAddress"))
    return {
        "directoryId": mint("GB", scheme, schemes[scheme]),
        "legalName": name,
        "legalForm": next((k for k in kinds if k), None),
        "legalJurisdiction": "GB" if country in ("", "GB") else None,
        "registrationAuthority": scheme,
        "registrationNumber": schemes[scheme],
        "legalStatus": FTS_STATUS,
        "legalAddress": _address(addressLines=[street] if street else [], city=_clean(address.get("locality")),
                                 postalCode=_clean(address.get("postalCode")),
                                 country=country if re.fullmatch(r"[A-Z]{2}", country) else "GB")
        if street or address.get("locality") else None,
        "website": _clean(details.get("url")) or None,
        "recordMode": "mirror",
    }


FIND_A_TENDER = Profile(
    source="gb-find-a-tender", job="ingest-gb-fts", store="gb-find-a-tender", filename="gb-find-a-tender",
    extension=".jsonl", file_url="", guard_names=True, ra="GB-PPON", read=fts_read, mapper=fts_record, plan=fts_plan,
    fetch=fts_fetch)

BATCH10 = (POLAND, GERMANY, NI_CHARITIES, FIND_A_TENDER)
