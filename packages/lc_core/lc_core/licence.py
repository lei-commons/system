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
_FIELDS = set(_TEXTS) | set(_URLS) | {"stated", "class", "permissions", "click_through", "verified_on"}
_HTML = re.compile(r"[<>]")


class LicenceError(ValueError):
    """A licence record is missing or invalid."""


def classes() -> tuple:
    """The six licence classes, in the order the licence-type filter lists them."""
    return CLASSES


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
                                  or any(c.isspace() for c in value) or len(value) > 500):
            fail(f"{field} must be an https address")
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
