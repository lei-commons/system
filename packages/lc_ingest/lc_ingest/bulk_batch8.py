"""Owner-supplied registers added 2026-12-20, on trial first (docs/source-trials.md).

Both are downloaded by the owner by hand, cleaned by data-downloads' tools (people's businesses and every person
column never written), and read here from the bundle the copy workflow puts in intake/<source>/.

- Sweden (Bolagsverket's bulk file of basic company data, an EU high-value dataset: free, no agreement; its page sits
  behind a captcha): every organisation with its form, names, registration and deregistration, pending procedures
  and postal address. Sole traders (their identifier is a personal identity number) and trading and limited
  partnerships are never in the cleaned files; the mapper skips them too. Only reviewed forms are kept; the trial
  names any other. No GLEIF code is confirmed for the register yet, so the directory ID is minted under
  SE-BOLAGSVERKET.
- Israel (the Corporations Authority's registers of amutot and public-benefit companies, data.gov.il): corporation
  number, Hebrew and English names, registration date, status and the organisation's address. Minted under IL-ICA,
  the Authority's corporation numbers, as the companies database (il-ica) is.
- Israel (the Corporations Authority's database of companies, data.gov.il ica_companies, added 2026-12-20): company
  number, names, type, status, incorporation date and registered address. Minted under IL-ICA too: a public-benefit
  company is in both files under one corporation number, so it is one entity. il-ica comes first in the registry,
  so in the snapshot merge the Registrar of Companies' record keeps every field and il-ica-npo only fills gaps. A
  foreign company's date is its registration in Israel, not its incorporation. A foreign company whose country the
  file doesn't give has no place at all, and is left out (owner, 2026-12-29).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from lc_core.directory_id import mint

from .bulk import Profile, _clean
from .bulk_batch3 import _address
from .countries import country_code
from .gleif import Skip
from .owner_supplied import fetch_for, locate_for, snapshot_read, tidy
from .repair import usable_name

DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _date(value) -> str | None:
    """A date the register gives, or None for one that can't be right (before 1600 or after today)."""
    value = _clean(value)[:10]
    return value if DATE.fullmatch(value) and "1600-01-01" <= value <= _today() else None


# ---- Sweden: Bolagsverket's bulk file (owner-supplied) ----

SE_PEOPLE = {"E", "HB", "KB"}  # sole traders; trading and limited partnerships
SE_FORMS = {  # reviewed: Bolagsverket's organisation form codes, in the register's own words
    "AB": "Aktiebolag", "BAB": "Bankaktiebolag", "BF": "Bostadsförening", "BFL": "Utländsk banks filial",
    "BRF": "Bostadsrättsförening", "EK": "Ekonomisk förening", "FAB": "Försäkringsaktiebolag", "FL": "Filial",
    "FOF": "Försäkringsförening", "I": "Ideell förening", "KHF": "Kooperativ hyresrättsförening",
    "MB": "Medlemsbank", "OFB": "Ömsesidigt försäkringsbolag", "OTPB": "Ömsesidigt tjänstepensionsbolag",
    "S": "Stiftelse", "SB": "Sparbank", "SCE": "Europakooperativ", "SE": "Europabolag", "SF": "Sambruksförening",
    "TPAB": "Tjänstepensionsaktiebolag", "TPF": "Tjänstepensionsförening", "TSF": "Trossamfund",
}
SE_BRANCHES = {"FL", "BFL"}  # a foreign company's Swedish branch: its registration is not an incorporation
SE_NUMBER = re.compile(r"\d{2}[2-9]\d{7}")  # an organisation number (a personal identity number's third digit is 0-1)
SE_PROCEDURES = (  # the pending procedure that names the status, first match wins
    ("KK", "Konkurs"), ("LI", "Likvidation"), ("FR", "Företagsrekonstruktion"), ("AC", "Ackord"),
    ("FU", "Fusion pågår"), ("DE", "Delning pågår"), ("GROM", "Gränsöverskridande omvandling pågår"),
)


def se_status(row: dict) -> str:
    if _clean(row.get("deregistered")) or _clean(row.get("deregistration_reason")):
        reason = _clean(row.get("deregistration_reason"))
        return f"Avregistrerad: {reason}" if reason else "Avregistrerad"
    codes = [c for c in _clean(row.get("procedures")).split("|") if c]
    for prefix, word in SE_PROCEDURES:
        if any(c.startswith(prefix) for c in codes):
            return word
    return "Registrerad"


def se_record(row: dict) -> dict:
    form = _clean(row.get("form")).upper()
    if form in SE_PEOPLE:
        raise Skip("a sole trader or a trading or limited partnership (people)")
    if form not in SE_FORMS:
        raise Skip(f"organisation form not reviewed: {form or 'none'}")
    number, name = _clean(row.get("orgnr")), _clean(row.get("name"))
    if not SE_NUMBER.fullmatch(number) or not name:
        raise Skip("no organisation number or name")
    others = [n for n in (_clean(x) for x in _clean(row.get("other_names")).split("|")) if n and n != name]
    branch = form in SE_BRANCHES
    street, town = _clean(row.get("street")), _clean(row.get("town"))
    return {
        "directoryId": mint("SE", "SE-BOLAGSVERKET", number),
        "legalName": name,
        "otherNames": others,
        "legalForm": SE_FORMS[form],
        "legalJurisdiction": None if branch else "SE",
        "registrationAuthority": "SE-BOLAGSVERKET",
        "registrationNumber": number,
        "legalStatus": se_status(row),
        "incorporationDate": None if branch else _date(row.get("registered")),
        "dissolutionDate": _date(row.get("deregistered")),
        "legalAddress": _address(addressLines=[street] if street else [], city=town,
                                 postalCode=_clean(row.get("postcode")), country="SE") if street or town else None,
        "recordMode": "mirror",
    }


SWEDEN = Profile(
    source="se-bolagsverket", job="ingest-se", store="se-bolagsverket", filename="se-bolagsverket",
    extension=".tar.gz", file_url="", guard_names=True, ra="SE-BOLAGSVERKET", read=snapshot_read("se"),
    mapper=se_record, locate=locate_for("se-bolagsverket"), fetch=fetch_for(), tidy=tidy)


# ---- Israel: the Corporations Authority's amutot and public-benefit companies (owner-supplied) ----

IL_NUMBER = re.compile(r"5\d{8}")  # a corporation number: 58 amutot; 51, 52, 56 companies
IL_FORMS = {"amuta": 'עמותה', "public-benefit-company": 'חברה לתועלת הציבור (חל"צ)'}


def il_record(row: dict) -> dict:
    kind = _clean(row.get("kind"))
    if kind not in IL_FORMS:
        raise Skip(f"kind not reviewed: {kind or 'none'}")
    number = _clean(row.get("number"))
    hebrew, english = _clean(row.get("name_he")), _clean(row.get("name_en"))
    if not IL_NUMBER.fullmatch(number) or not (hebrew or english):
        raise Skip("no corporation number or name")
    name = hebrew or english
    street = " ".join(x for x in (_clean(row.get("street")), _clean(row.get("house_number"))) if x)
    town = _clean(row.get("town"))
    return {
        "directoryId": mint("IL", "IL-ICA", number),
        "legalName": name,
        "otherNames": [english] if english and english != name else [],
        "legalForm": IL_FORMS[kind],
        "legalJurisdiction": "IL",
        "registrationAuthority": "IL-ICA",
        "registrationNumber": number,
        "legalStatus": _clean(row.get("status")) or None,
        "incorporationDate": _date(row.get("registered")),
        "legalAddress": _address(addressLines=[street] if street else [], city=town,
                                 postalCode=_clean(row.get("postcode")), country="IL") if street or town else None,
        "recordMode": "mirror",
    }


ISRAEL_NPO = Profile(
    source="il-ica-npo", job="ingest-il-npo", store="il-ica-npo", filename="il-ica-npo", extension=".tar.gz",
    file_url="", guard_names=True, ra="IL-ICA", read=snapshot_read("il"), mapper=il_record,
    locate=locate_for("il-ica-npo"), fetch=fetch_for(), tidy=tidy)



# ---- Israel: the Corporations Authority's database of companies (owner-supplied) ----

IL_COMPANY_FORMS = {"ישראלית חברה פרטית", "ישראלית חברה ציבורית", "ישראלית חברה אגח", "חוץ חברה פרטית",
                    "חוץ חברה ציבורית"}  # reviewed: Israeli private, public and bond-only; foreign private and public
IL_FOREIGN = "חוץ"
IL_COUNTRIES = {"ישראל": "IL", "ארצות הברית": "US", "אוסטריה": "AT", "גרמניה": "DE", "הולנד": "NL", "גיברלטר": "GI",
                "איטליה": "IT", "הממלכה המאוחדת-אנגליה": "GB", "שוויץ": "CH", "ספרד": "ES", "ברמודה": "BM",
                "פנמה": "PA", "קנדה": "CA", "איי הבתולה הבריטיים": "VG",
                # Added 2026-12-27: foreign companies whose country was outside the list above had no place at
                # all and were anomalous (1,239 in the trial). Hebrew names as the Authority writes them.
                "הממלכה המאוחדת": "GB", "אנגליה": "GB", "בריטניה": "GB", "סקוטלנד": "GB", "צרפת": "FR",
                "בלגיה": "BE", "לוקסמבורג": "LU", "אירלנד": "IE", "דנמרק": "DK", "שוודיה": "SE", "נורבגיה": "NO",
                "פינלנד": "FI", "פולין": "PL", "פורטוגל": "PT", "יוון": "GR", "קפריסין": "CY", "מלטה": "MT",
                "צ'כיה": "CZ", "הונגריה": "HU", "רומניה": "RO", "בולגריה": "BG", "רוסיה": "RU", "אוקראינה": "UA",
                "טורקיה": "TR", "ליכטנשטיין": "LI", "מונקו": "MC", "ג'רזי": "JE", "גרנזי": "GG", "האי מאן": "IM",
                "איי קיימן": "KY", "איי בהאמה": "BS", "בהאמה": "BS", "קוראסאו": "CW", "האנטילים ההולנדיים": "CW",
                "יפן": "JP", "סין": "CN", "הונג קונג": "HK", "סינגפור": "SG", "הודו": "IN", "קוריאה הדרומית": "KR",
                "דרום קוריאה": "KR", "טייוואן": "TW", "תאילנד": "TH", "אוסטרליה": "AU", "ניו זילנד": "NZ",
                "דרום אפריקה": "ZA", "מצרים": "EG", "ירדן": "JO", "איחוד האמירויות הערביות": "AE", "ברזיל": "BR",
                "ארגנטינה": "AR", "מקסיקו": "MX", "צ'ילה": "CL", "קולומביה": "CO", "פרו": "PE", "אורוגוואי": "UY",
                "מאוריציוס": "MU", "סיישל": "SC", "בליז": "BZ", "ארה\"ב": "US", "ארצות הברית של אמריקה": "US"}


def il_country(text: str) -> str:
    """An address's country as the Authority writes it, in Hebrew (or, now and then, an English name or code).
    A country not listed is left out, never guessed."""
    text = _clean(text)
    return IL_COUNTRIES.get(text) or country_code(text) or ""


def il_company_record(row: dict) -> dict:
    kind = _clean(row.get("type"))
    if kind not in IL_COMPANY_FORMS:
        raise Skip(f"corporation type not reviewed: {kind or 'none'}")
    number = _clean(row.get("number"))
    hebrew, english = _clean(row.get("name_he")), _clean(row.get("name_en"))
    if not IL_NUMBER.fullmatch(number) or not (hebrew or english):
        raise Skip("no company number or name")
    # Both names are registered. When the Hebrew one is unusable (a dot, a dash: 2026-12-27 trial) and the English
    # one isn't, the English one is the legal name; otherwise the Hebrew one is kept and screened as it is.
    name = english if english and not usable_name(hebrew) and usable_name(english) else (hebrew or english)
    foreign = kind.startswith(IL_FOREIGN)
    street = " ".join(x for x in (_clean(row.get("street")), _clean(row.get("house_number"))) if x)
    town = _clean(row.get("town"))
    country = il_country(row.get("country"))
    # Skipped here, not only by the screen: in measure mode production publishes what the screen would leave out
    # (config/sources.yaml volume_guard.anomalies_in_production).
    if foreign and not country:
        raise Skip("foreign company with no readable country")
    return {
        "directoryId": mint("IL", "IL-ICA", number),
        "legalName": name,
        "otherNames": [english] if english and english != name else [],
        "legalForm": kind,
        "legalJurisdiction": None if foreign else "IL",
        "registrationAuthority": "IL-ICA",
        "registrationNumber": number,
        "legalStatus": _clean(row.get("status")) or None,
        # A foreign company's date is its registration in Israel, not its incorporation.
        "incorporationDate": None if foreign else _date(row.get("incorporated")),
        "legalAddress": _address(addressLines=[street] if street else [], city=town,
                                 postalCode=_clean(row.get("postcode")), country=country) if street or town or country
        else None,
        "recordMode": "mirror",
    }


ISRAEL_COMPANIES = Profile(
    source="il-ica", job="ingest-il-ica", store="il-ica", filename="il-ica", extension=".tar.gz", file_url="",
    guard_names=True, ra="IL-ICA", read=snapshot_read("ilica"), mapper=il_company_record,
    locate=locate_for("il-ica"), fetch=fetch_for(), tidy=tidy)

BATCH8 = (SWEDEN, ISRAEL_NPO, ISRAEL_COMPANIES)
