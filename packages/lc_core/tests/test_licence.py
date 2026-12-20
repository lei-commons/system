"""lc_core.licence: the licence record of licence pass-through §3.1, and the registry's records."""

import collections
import datetime

import pytest
import yaml

from lc_core import licence, sources
from lc_core.licence import LicenceError, permissions_for, validate


def good(**changes):
    rec = {"id": "CC-BY-4.0", "name": "Creative Commons Attribution 4.0 International",
           "url": "https://creativecommons.org/licenses/by/4.0/", "version": "4.0", "stated": True,
           "class": "open-attribution", "permissions": permissions_for("open-attribution"),
           "attribution_text": "Source: Example register, CC BY 4.0; modified by lei-commons.",
           "terms_url": "https://example.org/terms", "click_through": False,
           "verified_by": "owner", "verified_on": "2026-12-20"}
    rec.update(changes)
    return rec


def perms(cls, **changes):
    return {**permissions_for(cls), **changes}


def refused(record, words):
    with pytest.raises(LicenceError) as e:
        validate(record, "example-src")
    assert words in str(e.value), str(e.value)
    assert "source example-src" in str(e.value)


def test_a_good_record_is_kept_with_defaults():
    rec = good()
    del rec["click_through"]
    out = validate(rec)
    assert out["click_through"] is False and out["notice_text"] is None and out["class"] == "open-attribution"


def test_dates_and_numeric_versions_from_yaml_are_accepted():
    out = validate(good(verified_on=datetime.date(2026, 12, 20), version=4.0))
    assert out["verified_on"] == "2026-12-20" and out["version"] == "4.0"


def test_the_six_classes():
    assert licence.classes() == ("public-domain", "open-attribution", "share-alike", "non-commercial",
                                 "no-derivatives", "provider-terms")
    for cls in licence.classes():
        attribution = permissions_for(cls)["attribution"]
        validate(good(**{"class": cls, "permissions": permissions_for(cls)},
                      attribution_text="Source: X." if attribution else None))


def test_unknown_class_is_refused():
    refused(good(**{"class": "open"}), "unknown class 'open'")
    with pytest.raises(LicenceError):
        permissions_for("open")


@pytest.mark.parametrize("cls,changes,words", [
    ("non-commercial", {"commercial": True}, "class non-commercial forbids commercial use"),
    ("no-derivatives", {"adaptation": True}, "class no-derivatives forbids adaptation"),
    ("public-domain", {"attribution": True}, "class public-domain requires no attribution"),
    ("public-domain", {"commercial": False}, "class public-domain allows commercial use"),
    ("share-alike", {"share_alike": False}, "class share-alike requires share-alike"),
    ("open-attribution", {"share_alike": True}, "class open-attribution has no share-alike condition"),
    ("open-attribution", {"commercial": False}, "class open-attribution allows commercial use"),
    ("open-attribution", {"attribution": False}, "class open-attribution requires attribution"),
])
def test_a_class_contradicting_its_permissions_is_refused(cls, changes, words):
    refused(good(**{"class": cls, "permissions": perms(cls, **changes)}), words)


def test_nc_nd_and_nc_sa_fit():
    validate(good(**{"class": "no-derivatives", "permissions": perms("no-derivatives", commercial=False)}))
    validate(good(**{"class": "non-commercial", "permissions": perms("non-commercial", share_alike=True)}))


def test_no_redistribution_is_refused():
    refused(good(permissions=perms("open-attribution", redistribution=False)), "redistribution is false")


def test_no_stated_licence_needs_label_and_basis_and_provider_terms():
    provider = {"class": "provider-terms", "permissions": permissions_for("provider-terms"), "stated": False,
                "name": None, "url": None}
    refused(good(**provider), "needs label")
    refused(good(**provider, label=licence.PROVIDER_LABEL), "needs label")
    refused(good(**provider, basis="Published for the public by the register."), "needs label")
    ok = validate(good(**provider, label=licence.PROVIDER_LABEL, basis="Published for the public by the register."))
    assert ok["stated"] is False and ok["label"] == licence.PROVIDER_LABEL
    refused(good(**{**provider, "class": "open-attribution", "permissions": permissions_for("open-attribution")},
                 label=licence.PROVIDER_LABEL, basis="b"), "is class provider-terms")


def test_a_stated_licence_needs_a_name():
    refused(good(name=None), "needs its name")


def test_click_through_needs_terms_url():
    refused(good(click_through=True, terms_url=None), "click_through needs terms_url")
    assert validate(good(click_through=True))["click_through"] is True
    refused(good(click_through="yes"), "click_through must be true or false")


@pytest.mark.parametrize("field", ["url", "terms_url"])
@pytest.mark.parametrize("value", ["http://example.org/terms", "ftp://x", "https://exa mple.org", "", 5])
def test_urls_must_be_https(field, value):
    refused(good(**{field: value}), f"{field} must be an https address")


def test_html_long_or_empty_texts_and_unknown_fields_are_refused():
    refused(good(attribution_text="<a href='x'>Source</a>"), "must not hold HTML")
    refused(good(basis="x" * 601), "longer than 600")
    refused(good(name="  "), "name must be non-empty text")
    refused(good(licence_url="https://x"), "unknown field(s) licence_url")
    refused(good(permissions={**permissions_for("open-attribution"), "resale": True}), "unknown permission")


def test_missing_permissions_ids_and_dates_are_refused():
    p = permissions_for("open-attribution")
    del p["indicate_changes"]
    refused(good(permissions=p), "permissions need true or false for indicate_changes")
    refused(good(permissions="all"), "permissions must be a mapping")
    refused(good(id=None), "id is required")
    refused(good(verified_by=None), "verified_by is required")
    refused(good(verified_on="20 Dec 2026"), "verified_on must be a date")
    refused(good(stated="yes"), "stated must be true or false")
    refused(good(attribution_text=None), "attribution_text is required")
    with pytest.raises(LicenceError):
        validate(["CC0"])


def test_registry_every_built_source_has_a_valid_record():
    """config/sources.yaml: a built source without a valid licence record fails CI."""
    records = licence.records()
    built = [p["id"] for p in sources.pipelines()]
    assert sorted(records) == sorted(built)
    by_class = collections.Counter(r["class"] for r in records.values())
    assert set(by_class) <= set(licence.classes())
    # Owner decision 2026-12-06: a source with no stated licence carries the provider label, never a guess.
    for sid, rec in records.items():
        if not rec["stated"]:
            assert rec["class"] == "provider-terms" and rec["label"] == licence.PROVIDER_LABEL, sid


def test_registry_record_lookup(tmp_path):
    assert licence.record("gleif")["id"] == "CC0-1.0"
    assert licence.record("no-such-source") is None
    data = yaml.safe_load(sources.DEFAULT_PATH.read_text(encoding="utf-8"))
    built = next(s for s in data["sources"] if s.get("pipeline"))
    del built["licence_record"]
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(LicenceError, match=f"source {built['id']}: a built source needs a licence_record"):
        licence.records(path)
    assert licence.record(built["id"], path) is None
