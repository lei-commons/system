"""A source's licence record (licence pass-through, model D; owner decisions 2026-12-06, go-ahead 2026-12-20).

Every built source carries its licence as a structured record, ``licence_record:`` in config/sources.yaml
(docs repo: 04-designs/licence-pass-through-design.md §3.1). The record is passed through as-is to the source's
datasets, the API, DeDi and the site, and its class drives the licence-type filter. (The older one-line
``licence:`` text stays beside it: the site, the snapshot's notice and DeDi still read that text until the
later phases move them to this record.)

The record is checked when read, so a wrong one stops a build before anything is written. It is refused when:
- its class isn't one of the six classes, or contradicts its permissions (a non-commercial class that allows
  commercial use, a no-derivatives class that allows adaptation, a public-domain class that requires
  attribution, a share-alike class without share-alike...);
- it doesn't allow redistribution (such a source is not admitted);
- it states no licence (``stated: false``) without the label shown instead and the written basis;
- it needs a click-through without the terms page to accept;
- a URL isn't https, a text holds HTML, or a field is unknown or of the wrong type.

>>> r = validate({"id": "CC0-1.0", "name": "CC0 1.0", "url": "https://creativecommons.org/publicdomain/zero/1.0/",
...               "stated": True, "class": "public-domain", "permissions": permissions_for("public-domain"),
...               "verified_by": "owner", "verified_on": "2026-12-06"})
>>> r["class"], r["permissions"]["attribution"], r["click_through"]
('public-domain', False, False)
>>> validate({**r, "class": "non-commercial"})
Traceback (most recent call last):
...
lc_core.licence.LicenceError: licence CC0-1.0: class non-commercial forbids commercial use, but permissions.commercial is true

**The admin's overlay** (design §3.2, owner decision 5). An admin may correct a source's licence URL and
statements on the Data sources page without a pull request. Those edits are kept in ``licence-edits.json`` in
the control bucket (lc_core.licence_edits writes it, with a fresh authenticator code, and logs every edit) and
laid over the registry's record by ``effective``, which the snapshot, DeDi, the site and the API read. Only
the fields in ``EDITABLE`` can be changed this way; ``class`` and ``permissions`` (and ``id`` and ``stated``)
change what users may do, so they need a pull request. An overlay that can't be read, or a source's edits that
don't make a valid record, never stop a build: the registry's values are used and a warning is reported.

>>> overlay = {"sources": {"gleif": {"fields": {"verified_by": "owner", "class": "share-alike"}}}}
>>> warnings = []
>>> rec = effective("gleif", overlay=overlay, warnings=warnings)
>>> rec["verified_by"], rec["class"]
('owner', 'public-domain')
>>> warnings
['licence overlay, source gleif: ignored class (it needs a pull request)']
"""

from __future__ import annotations

import datetime
import os
import re
from pathlib import Path

import yaml

DEFAULT_PATH = Path(__file__).resolve().parents[3] / "config" / "sources.yaml"
KEY = "licence_record"  # the registry field; ``licence`` is the older one-line text, still read as such

CLASSES = ("public-domain", "open-attribution", "share-alike", "non-commercial", "no-derivatives", "provider-terms")
PERMISSIONS = ("commercial", "adaptation", "redistribution", "share_alike", "attribution", "indicate_changes",
               "no_endorsement")
PROVIDER_LABEL = "Licence terms as per the data source provider"

_TEXTS = {"id": 64, "name": 200, "version": 32, "label": 200, "basis": 600, "attribution_text": 600,
          "notice_text": 600, "verified_by": 100}
_URLS = ("url", "terms_url")
URL_MAX = 500
_FIELDS = set(_TEXTS) | set(_URLS) | {"stated", "class", "permissions", "click_through", "verified_on"}
_HTML = re.compile(r"[<>]")
_URL_BAD = re.compile(r"[\s<>\"'`\\]")

# The admin's overlay (design §3.2): what an admin may change on the Data sources page, and what needs a pull request.
OVERLAY_NAME = "licence-edits.json"
EDITABLE = ("url", "name", "version", "label", "basis", "attribution_text", "notice_text", "terms_url", "click_through",
            "verified_by", "verified_on")
NEEDS_PR = ("id", "stated", "class", "permissions")


class LicenceError(ValueError):
    """A licence record is missing or invalid."""


def classes() -> tuple:
    """The six licence classes, in the order the licence-type filter lists them."""
    return CLASSES


def limits() -> dict:
    """{field: the most characters it may hold}, for the texts and the URLs (an editor's counters).

    >>> limits()["basis"], limits()["url"]
    (600, 500)
    """
    return {**_TEXTS, **{k: URL_MAX for k in _URLS}}


def permissions_for(licence_class: str) -> dict:
    """The usual permissions of a class, as a starting point for a record (a record states its own).

    >>> permissions_for("open-attribution")["attribution"], permissions_for("no-derivatives")["adaptation"]
    (True, False)
    """
    if licence_class not in CLASSES:
        raise LicenceError(f"unknown licence class {licence_class!r}; one of {', '.join(CLASSES)}")
    base = {"commercial": True, "adaptation": True, "redistribution": True, "share_alike": False,
            "attribution": True, "indicate_changes": False, "no_endorsement": False}
    return {**base, **{
        "public-domain": {"attribution": False},
        "open-attribution": {},
        "share-alike": {"share_alike": True},
        "non-commercial": {"commercial": False},
        "no-derivatives": {"adaptation": False},
        "provider-terms": {},
    }[licence_class]}


def _contradictions(cls: str, p: dict) -> list:
    """What a class says about its permissions, and which of them the record breaks."""
    rules = {
        "public-domain": {"commercial": True, "adaptation": True, "share_alike": False, "attribution": False},
        "open-attribution": {"commercial": True, "adaptation": True, "share_alike": False, "attribution": True},
        "share-alike": {"adaptation": True, "share_alike": True, "attribution": True},
        "non-commercial": {"commercial": False},
        "no-derivatives": {"adaptation": False},
        "provider-terms": {},
    }[cls]
    wording = {
        ("commercial", True): "allows commercial use", ("commercial", False): "forbids commercial use",
        ("adaptation", True): "allows adaptation", ("adaptation", False): "forbids adaptation",
        ("share_alike", True): "requires share-alike", ("share_alike", False): "has no share-alike condition",
        ("attribution", True): "requires attribution", ("attribution", False): "requires no attribution",
    }
    # Non-commercial and no-derivatives say nothing about the other flags, so CC BY-NC-SA and CC BY-NC-ND fit.
    return [f"class {cls} {wording[(k, v)]}, but permissions.{k} is {str(p[k]).lower()}"
            for k, v in rules.items() if p[k] != v]


def validate(record, source_id: str = "") -> dict:
    """The record, checked, with defaults filled in (``click_through`` false; missing optional texts None).
    Raises LicenceError naming the source and the first problem."""
    where = f"source {source_id}: " if source_id else ""
    if not isinstance(record, dict):
        raise LicenceError(f"{where}{KEY} must be a mapping")
    lid = record.get("id")
    where += f"licence {lid}: " if isinstance(lid, str) and lid else ""

    def fail(why):
        raise LicenceError(f"{where}{why}")

    unknown = sorted(set(record) - _FIELDS)
    if unknown:
        fail(f"unknown field(s) {', '.join(unknown)}")
    out = {}
    for field, limit in _TEXTS.items():
        value = record.get(field)
        if value is None:
            out[field] = None
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool) and field == "version":
            value = str(value)  # version: 4.0 in YAML is a number
        if not isinstance(value, str) or not value.strip():
            fail(f"{field} must be non-empty text")
        if len(value) > limit:
            fail(f"{field} is longer than {limit} characters")
        if _HTML.search(value):
            fail(f"{field} must not hold HTML")
        out[field] = value.strip()
    for field in _URLS:
        value = record.get(field)
        if value is not None and (not isinstance(value, str) or not value.startswith("https://")
                                  or len(value) <= len("https://") or _URL_BAD.search(value) or len(value) > URL_MAX):
            fail(f"{field} must be an https address (up to {URL_MAX} characters, no spaces, quotes or <>)")
        out[field] = value
    if not out["id"]:
        fail("id is required")
    if not out["verified_by"]:
        fail("verified_by is required")
    on = record.get("verified_on")
    if isinstance(on, datetime.date):
        on = on.isoformat()
    try:
        datetime.date.fromisoformat(on)
    except (TypeError, ValueError):
        fail("verified_on must be a date, YYYY-MM-DD")
    out["verified_on"] = on

    stated = record.get("stated")
    if not isinstance(stated, bool):
        fail("stated must be true or false")
    out["stated"] = stated
    if stated and not out["name"]:
        fail("a stated licence needs its name")
    if not stated and not (out["label"] and out["basis"]):
        fail("a source with no stated licence needs label (shown instead of a name) and basis (the written "
             "basis for redistributing it)")

    cls = record.get("class")
    if cls not in CLASSES:
        fail(f"unknown class {cls!r}; one of {', '.join(CLASSES)}")
    out["class"] = cls
    if not stated and cls != "provider-terms":
        fail(f"a source with no stated licence is class provider-terms, not {cls}")

    perms = record.get("permissions")
    if not isinstance(perms, dict):
        fail("permissions must be a mapping")
    extra = sorted(set(perms) - set(PERMISSIONS))
    if extra:
        fail(f"unknown permission(s) {', '.join(extra)}")
    missing = [k for k in PERMISSIONS if not isinstance(perms.get(k), bool)]
    if missing:
        fail(f"permissions need true or false for {', '.join(missing)}")
    out["permissions"] = {k: perms[k] for k in PERMISSIONS}
    if not perms["redistribution"]:
        fail("permissions.redistribution is false: a source that may not be redistributed is not admitted")
    problems = _contradictions(cls, perms)
    if problems:
        fail(problems[0])
    if perms["attribution"] and not out["attribution_text"]:
        fail("permissions.attribution is true, so attribution_text is required")

    click = record.get("click_through", False)
    if not isinstance(click, bool):
        fail("click_through must be true or false")
    if click and not out["terms_url"]:
        fail("click_through needs terms_url, the terms users accept")
    out["click_through"] = click
    return out


def _path(path):
    return path or os.environ.get("LC_SOURCES_CONFIG") or DEFAULT_PATH


def _sources(path=None) -> list:
    return (yaml.safe_load(Path(_path(path)).read_text(encoding="utf-8")) or {}).get("sources", [])


def record(source_id: str, path=None):
    """A source's licence record, checked, or None if the registry gives it none.

    >>> record("gleif")["class"]
    'public-domain'
    >>> record("no-such-source") is None
    True
    """
    source = next((s for s in _sources(path) if s.get("id") == source_id), None)
    if not source or source.get(KEY) is None:
        return None
    return validate(source[KEY], source_id)


def records(path=None) -> dict:
    """{source id: checked record} for every built source (one with a pipeline). Raises LicenceError if a
    built source has no record, or a record is invalid."""
    out = {}
    for source in _sources(path):
        if not source.get("pipeline"):
            if source.get(KEY) is not None:
                validate(source[KEY], source["id"])
            continue
        if source.get(KEY) is None:
            raise LicenceError(f"source {source['id']}: a built source needs a {KEY} (licence pass-through §3.1)")
        out[source["id"]] = validate(source[KEY], source["id"])
    return out


# ---- the admin's overlay (design §3.2) ----

def _registry(registry) -> list:
    """The registry's sources: a list of source entries as given, or read from a path (None: the default)."""
    return list(registry) if isinstance(registry, (list, tuple)) else _sources(registry)


def _warn(warnings, message):
    if warnings is not None:
        warnings.append(message)


def overlay_entries(overlay, warnings=None) -> dict:
    """{source id: {field: value}} as stored in the overlay; {} for none. A malformed overlay, or a malformed entry,
    counts as none, with a warning, so it never stops a reader."""
    if overlay is None:
        return {}
    sources = overlay.get("sources", {}) if isinstance(overlay, dict) else None
    if not isinstance(sources, dict):
        _warn(warnings, "licence overlay: unreadable (not the expected shape); the registry's values are used")
        return {}
    out = {}
    for sid, entry in sources.items():
        fields = entry.get("fields") if isinstance(entry, dict) else None
        if not isinstance(fields, dict):
            _warn(warnings, f"licence overlay, source {sid}: unreadable entry; the registry's values are used")
            continue
        out[sid] = fields
    return out


def overlaid(base: dict, fields: dict, source_id: str = "") -> dict:
    """The registry's record ``base`` (as the registry gives it) with an admin's ``fields`` laid over it, checked.
    Raises LicenceError if a field isn't one an admin may edit, or the result isn't a valid record."""
    needs_pr = sorted(set(fields) & set(NEEDS_PR))
    if needs_pr:
        raise LicenceError(f"source {source_id}: {', '.join(needs_pr)} can't be changed here: changing them changes "
                           "what users may do, so they need a pull request")
    unknown = sorted(set(fields) - set(EDITABLE))
    if unknown:
        raise LicenceError(f"source {source_id}: unknown licence field(s) {', '.join(unknown)}")
    return validate({**base, **fields}, source_id)


def _applied(source_id: str, base: dict, fields: dict, warnings):
    """(record, applied) for one source's overlay fields: the registry's checked record if they don't apply."""
    ignored = sorted(k for k in fields if k not in EDITABLE)
    if ignored:
        why = "it needs a pull request" if set(ignored) <= set(NEEDS_PR) else "not editable"
        _warn(warnings, f"licence overlay, source {source_id}: ignored {', '.join(ignored)} ({why})")
    usable = {k: v for k, v in fields.items() if k in EDITABLE}
    try:
        return overlaid(base, usable, source_id), bool(usable)
    except LicenceError as exc:
        _warn(warnings, f"licence overlay, source {source_id}: {str(exc).removeprefix(f'source {source_id}: ')}; "
                        "the registry's values are used")
        return validate(base, source_id), False


def effective(source_id: str, registry=None, overlay=None, warnings=None):
    """A source's licence record as everything should show it: the registry's record with the admin's overlay laid
    over it. None if the registry gives the source no record.

    ``registry`` is the list of the registry's source entries (or a path to sources.yaml; None reads the default),
    ``overlay`` the parsed ``licence-edits.json`` (None if there is none). It never raises because of the overlay:
    fields that need a pull request are ignored, and edits that don't make a valid record are dropped for that
    source (its registry record is used); each is reported in ``warnings`` (a list, appended to) when one is given.
    The registry's own record is checked as ``record`` checks it, and raises LicenceError if it is wrong.
    """
    source = next((s for s in _registry(registry) if s.get("id") == source_id), None)
    if not source or source.get(KEY) is None:
        return None
    fields = overlay_entries(overlay, warnings).get(source_id)
    if not fields:
        return validate(source[KEY], source_id)
    return _applied(source_id, source[KEY], fields, warnings)[0]


def effective_records(registry=None, overlay=None) -> tuple:
    """({source id: effective record}, warnings) for every source the registry gives a record. Like ``effective``,
    it never raises because of the overlay; edits for a source with no registry record are reported, unused."""
    sources, warnings = _registry(registry), []
    entries = overlay_entries(overlay, warnings)
    with_record = {s.get("id") for s in sources if s.get(KEY) is not None}
    for sid in sorted(set(entries) - with_record):
        warnings.append(f"licence overlay, source {sid}: the registry gives it no licence record, so its edits are unused")
    out = {}
    for source in sources:
        if source.get(KEY) is not None:
            fields = entries.get(source["id"])
            out[source["id"]] = (_applied(source["id"], source[KEY], fields, warnings)[0] if fields
                                 else validate(source[KEY], source["id"]))
    return out, warnings


def not_copied(source_id: str, registry=None, overlay=None) -> list:
    """The overlay's fields for a source that still differ from the registry: edits not yet copied to sources.yaml by
    a pull request. Once a pull request copies an edit, the two agree and it stops counting. Edits that aren't
    applied (they need a pull request, or don't make a valid record) are left out."""
    source = next((s for s in _registry(registry) if s.get("id") == source_id), None)
    fields = overlay_entries(overlay).get(source_id) or {}
    if not source or source.get(KEY) is None or not fields:
        return []
    base = validate(source[KEY], source_id)
    merged, applied = _applied(source_id, source[KEY], fields, None)
    return [k for k in EDITABLE if applied and k in fields and merged[k] != base[k]]


def load_overlay(fetch) -> tuple:
    """(overlay, warnings) from ``fetch()``, which returns the parsed overlay or None if there is none, and may raise.
    An overlay that can't be read, or isn't a JSON object, is reported and used as none: it never stops a build.
    (Problems inside it are reported by ``effective`` and ``effective_records``.)"""
    try:
        overlay = fetch()
    except Exception as exc:  # the overlay never blocks a build (design §3.2)
        return None, [f"licence overlay: unreadable ({type(exc).__name__}); the registry's values are used"]
    if overlay is None or isinstance(overlay, dict):
        return overlay, []
    return None, ["licence overlay: unreadable (not the expected shape); the registry's values are used"]
