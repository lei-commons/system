"""The admin's licence overlay (licence pass-through §3.2): lc_core.licence.effective, lc_core.licence_edits, and the
licence-edit owner action (lc_core.owner)."""

import json

import pytest

from lc_core import licence, licence_edits as le
from lc_core.decisions import to_event
from lc_core.licence import permissions_for
from lc_core.owner import Conflict, perform
from lc_core.totp import MemorySteps, Verifier, code_at

SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
NOW = "2026-12-21T09:00:00Z"
FI = {"id": "CC-BY-4.0", "name": "Creative Commons Attribution 4.0 International",
      "url": "https://creativecommons.org/licenses/by/4.0/", "version": 4.0, "stated": True, "label": None, "basis": None,
      "class": "open-attribution", "permissions": permissions_for("open-attribution"),
      "attribution_text": "Source: Finnish Patent and Registration Office (PRH), CC BY 4.0.", "notice_text": None,
      "terms_url": None, "click_through": False, "verified_by": "owner", "verified_on": "2026-12-06"}
IN = {"id": "MCA-India-Terms", "name": None, "url": None, "version": None, "stated": False,
      "label": licence.PROVIDER_LABEL, "basis": "Public register published by the Ministry.", "class": "provider-terms",
      "permissions": permissions_for("provider-terms"), "attribution_text": "Ministry of Corporate Affairs, Government of India.",
      "terms_url": "https://www.mca.gov.in/terms", "verified_by": "owner", "verified_on": "2026-12-06"}
BASE = [
    {"id": "fi-prh", "name": "Finland", "licence_record": FI, "pipeline": {"job": "ingest-bulk", "store": "fi-prh"}},
    {"id": "in-mca", "name": "India MCA", "licence_record": IN},
    {"id": "us-co-sos", "name": "Colorado"},  # no licence record yet
]
SOURCES = [{"job": "ingest-gleif", "label": "GLEIF"}]


def overlay(sid="fi-prh", **fields):
    return {"sources": {sid: {"fields": fields, "edited_by": "owner:o", "edited_at": NOW}}}


# ---- reading: the overlay laid over the registry ----

def test_without_an_overlay_the_registry_record_is_used():
    assert licence.effective("fi-prh", BASE) == licence.validate(FI, "fi-prh")
    assert licence.effective("fi-prh", BASE, {}) == licence.effective("fi-prh", BASE, None)
    assert licence.effective("us-co-sos", BASE, overlay("us-co-sos", url="https://x.example")) is None
    assert licence.effective("nowhere", BASE) is None


def test_the_overlay_is_laid_over_the_registry():
    warnings = []
    rec = licence.effective("fi-prh", BASE, overlay(url="https://creativecommons.org/licenses/by/4.0/legalcode",
                                                    notice_text="Licensed under CC BY 4.0.", verified_on="2026-12-21"),
                            warnings)
    assert rec["url"].endswith("/legalcode") and rec["notice_text"] == "Licensed under CC BY 4.0."
    assert rec["verified_on"] == "2026-12-21" and rec["class"] == "open-attribution" and rec["version"] == "4.0"
    assert warnings == []
    assert FI["url"] == "https://creativecommons.org/licenses/by/4.0/"  # the registry isn't touched


@pytest.mark.parametrize("field,value", [("class", "public-domain"), ("permissions", {"commercial": False}),
                                         ("id", "CC0-1.0"), ("stated", False)])
def test_class_permissions_id_and_stated_in_the_overlay_are_never_applied(field, value):
    warnings = []
    rec = licence.effective("fi-prh", BASE, overlay(**{field: value, "verified_by": "owner (re-checked)"}), warnings)
    assert rec[field] == licence.validate(FI)[field] and rec["verified_by"] == "owner (re-checked)"
    assert warnings == [f"licence overlay, source fi-prh: ignored {field} (it needs a pull request)"]


@pytest.mark.parametrize("fields,words", [
    ({"url": "http://creativecommons.org/licenses/by/4.0/"}, "url must be an https address"),
    ({"terms_url": "https://example.org/<script>"}, "terms_url must be an https address"),
    ({"attribution_text": "<b>PRH</b>"}, "attribution_text must not hold HTML"),
    ({"basis": "x" * 601}, "basis is longer than 600 characters"),
    ({"click_through": True}, "click_through needs terms_url"),
    ({"attribution_text": None}, "attribution_text is required"),
    ({"verified_on": "21/12/2026"}, "verified_on must be a date"),
    ({"colour": "red"}, "ignored colour (not editable)"),
])
def test_an_invalid_overlay_falls_back_to_the_registry_with_a_warning(fields, words):
    warnings = []
    rec = licence.effective("fi-prh", BASE, overlay(**fields), warnings)
    assert rec == licence.validate(FI, "fi-prh")
    assert any(words in w for w in warnings), warnings


@pytest.mark.parametrize("bad", [["not", "an", "object"], {"sources": []}, {"sources": {"fi-prh": "url"}},
                                 {"sources": {"fi-prh": {"fields": "x"}}}, "text"])
def test_a_malformed_overlay_never_raises(bad):
    warnings = []
    assert licence.effective("fi-prh", BASE, bad, warnings) == licence.validate(FI, "fi-prh")
    assert warnings and "unreadable" in warnings[0]
    records, warnings = licence.effective_records(BASE, bad)
    assert sorted(records) == ["fi-prh", "in-mca"] and warnings


def test_effective_records_reports_each_problem_and_keeps_the_good_edits():
    o = {"sources": {"fi-prh": {"fields": {"url": "ftp://nope"}}, "in-mca": {"fields": {"basis": "Published register."}},
                     "us-co-sos": {"fields": {"url": "https://x.example"}}}}
    records, warnings = licence.effective_records(BASE, o)
    assert records["fi-prh"]["url"] == FI["url"] and records["in-mca"]["basis"] == "Published register."
    assert len(warnings) == 2 and "us-co-sos" in warnings[0] and "fi-prh" in warnings[1]


def test_an_unreadable_overlay_is_reported_and_used_as_none():
    def broken():
        raise PermissionError("403")

    assert licence.load_overlay(broken) == (None, ["licence overlay: unreadable (PermissionError); the registry's values are used"])
    assert licence.load_overlay(lambda: None) == (None, [])
    assert licence.load_overlay(lambda: [1])[0] is None and licence.load_overlay(lambda: [1])[1]
    o = overlay(url="https://x.example/licence")
    assert licence.load_overlay(lambda: o) == (o, [])


def test_the_real_registry_reads_through_an_empty_overlay():
    records, warnings = licence.effective_records(None, {})
    built = licence.records()
    assert built and set(built) <= set(records) and all(records[k] == v for k, v in built.items())
    assert warnings == []


def test_not_copied_counts_edits_until_a_pull_request_copies_them():
    o = overlay(url="https://creativecommons.org/licenses/by/4.0/legalcode", verified_by="owner")  # verified_by: same
    assert licence.not_copied("fi-prh", BASE, o) == ["url"]
    copied = [{**BASE[0], "licence_record": {**FI, "url": "https://creativecommons.org/licenses/by/4.0/legalcode"}}]
    assert licence.not_copied("fi-prh", copied, o) == []
    assert licence.not_copied("fi-prh", BASE, overlay(url="ftp://x")) == []  # not applied, so nothing to copy
    assert licence.not_copied("fi-prh", BASE, overlay(**{"class": "public-domain"})) == []
    assert licence.not_copied("in-mca", BASE, o) == [] and licence.not_copied("nowhere", BASE, o) == []


# ---- writing: lc_core.licence_edits ----

def test_an_edit_keeps_what_differs_from_the_registry_and_its_history():
    new, changed, before, after = le.edit({}, BASE, "in-mca", {"url": "https://www.mca.gov.in/content/mca/global/en/data-and-reports.html",
                                                                "basis": " Public register; owner-supplied download. "},
                                          "owner:o", NOW)
    assert changed == ["url", "basis"] and before == {"url": None, "basis": IN["basis"]}
    assert after["basis"] == "Public register; owner-supplied download."
    assert new["sources"]["in-mca"] == {"fields": after, "edited_by": "owner:o", "edited_at": NOW}
    assert new["history"] == [{"at": NOW, "by": "owner:o", "source": "in-mca", "change": "licence-edit",
                               "before": before, "after": after}]
    assert licence.effective("in-mca", BASE, new)["url"].startswith("https://www.mca.gov.in/content")
    # a second edit keeps the first, and an emptied optional text clears it
    new2, changed, before, after = le.edit(new, BASE, "in-mca", {"terms_url": "", "verified_on": "2026-12-21"}, "owner:o", NOW)
    assert changed == ["terms_url", "verified_on"] and after == {"terms_url": None, "verified_on": "2026-12-21"}
    assert set(new2["sources"]["in-mca"]["fields"]) == {"url", "basis", "terms_url", "verified_on"}
    assert le.history(new2, "in-mca")[0] == {"at": NOW, "by": "owner:o", "field": "terms_url",
                                             "old": "https://www.mca.gov.in/terms", "new": None}
    assert len(le.history(new2, "in-mca")) == 4 and le.history(new2, "fi-prh") == []


def test_setting_a_field_back_to_the_registry_value_takes_it_out_of_the_overlay():
    new, *_ = le.edit({}, BASE, "fi-prh", {"verified_by": "counsel"}, "owner:o", NOW)
    new, changed, *_ = le.edit(new, BASE, "fi-prh", {"verified_by": "owner"}, "owner:o", NOW)
    assert changed == ["verified_by"] and "fi-prh" not in new["sources"] and len(new["history"]) == 2
    assert licence.not_copied("fi-prh", BASE, new) == []


@pytest.mark.parametrize("fields,words", [
    ({"class": "public-domain"}, "class can't be changed here: it changes what users may do, so it needs a pull request"),
    ({"permissions": {"commercial": False}, "class": "non-commercial"}, "class, permissions can't be changed here"),
    ({"id": "CC0-1.0"}, "id can't be changed here"),
    ({"stated": False}, "stated can't be changed here"),
    ({"licence": "CC BY"}, "aren't licence fields"),
    ({"url": "http://creativecommons.org/"}, "url must be an https address"),
    ({"url": "javascript:alert(1)"}, "url must be an https address"),
    ({"url": "https://example.org/a b"}, "url must be an https address"),
    ({"terms_url": "https://example.org/\"onmouseover=x"}, "terms_url must be an https address"),
    ({"name": "<i>CC</i>"}, "name must not hold HTML"),
    ({"attribution_text": "x" * 601}, "attribution_text is longer than 600 characters"),
    ({"verified_by": "x" * 101}, "verified_by is longer than 100 characters"),
    ({"click_through": True}, "click_through needs terms_url"),
    ({"click_through": "yes"}, "click_through must be true or false"),
    ({"name": ""}, "a stated licence needs its name"),
    ({"attribution_text": " "}, "attribution_text is required"),
    ({"verified_on": "yesterday"}, "verified_on must be a date"),
    ({"version": "4.0"}, "nothing changed"),
    ({}, "nothing changed"),
])
def test_refused_edits(fields, words):
    with pytest.raises(le.Invalid) as e:
        le.edit({}, BASE, "fi-prh", fields, "owner:o", NOW)
    assert words in str(e.value), str(e.value)


def test_edits_to_a_source_without_a_record_or_without_a_source_are_refused():
    with pytest.raises(le.Invalid, match="no licence record in the registry yet"):
        le.edit({}, BASE, "us-co-sos", {"url": "https://x.example"}, "owner:o", NOW)
    with pytest.raises(le.Invalid, match="there is no source nowhere"):
        le.edit({}, BASE, "nowhere", {"url": "https://x.example"}, "owner:o", NOW)
    with pytest.raises(le.Invalid, match="fields must be an object"):
        le.edit({}, BASE, "fi-prh", ["url"], "owner:o", NOW)


def test_a_click_through_and_its_terms_page_can_be_set_together():
    new, changed, _, after = le.edit({}, BASE, "fi-prh", {"click_through": True, "terms_url": "https://prh.fi/terms"},
                                     "owner:o", NOW)
    assert changed == ["terms_url", "click_through"] and after == {"terms_url": "https://prh.fi/terms", "click_through": True}


def test_stale_edits_that_no_longer_apply_are_dropped_by_the_next_save():
    stale = overlay(url="ftp://stale")  # e.g. written before a stricter rule
    new, changed, before, _ = le.edit(stale, BASE, "fi-prh", {"verified_on": "2026-12-22"}, "owner:o", NOW)
    assert changed == ["verified_on"] and new["sources"]["fi-prh"]["fields"] == {"verified_on": "2026-12-22"}
    assert before == {"verified_on": "2026-12-06"}


def test_history_is_capped():
    o = {}
    for i in range(le.MAX_HISTORY + 5):
        o, *_ = le.edit(o, BASE, "fi-prh", {"verified_by": f"owner {i}"}, "owner:o", NOW)
    assert len(o["history"]) == le.MAX_HISTORY and o["history"][-1]["after"] == {"verified_by": f"owner {le.MAX_HISTORY + 4}"}


# ---- the owner action: licence-edit:<source> ----

class Clock:
    t = 1_800_000_000.0

    def __call__(self):
        return self.t


class Backend:
    def __init__(self):
        self.approvals, self.edits, self.licence, self.licence_gen = {}, {}, {}, 0
        self.events, self.conflict, self.unreadable = [], False, False

    def read_approvals(self):
        return dict(self.approvals), 0

    def read_edits(self):
        return self.edits, 0

    def write_edits(self, edits, generation):
        raise AssertionError("a licence edit never writes the source edits")

    def read_licence_edits(self):
        if self.unreadable:
            raise OSError("bucket unavailable")
        return self.licence, self.licence_gen

    def write_licence_edits(self, overlay, generation):
        if self.conflict or generation != self.licence_gen:
            raise Conflict("it changed meanwhile; try again")
        self.licence, self.licence_gen = overlay, generation + 1

    def record(self, event):
        self.events.append(event)


@pytest.fixture
def env():
    clock = Clock()
    backend = Backend()
    verifier = Verifier(MemorySteps(), clock=clock)

    def act(action, data=None, reason="", code=None, advance=True):
        clock.t += 30 if advance else 0
        code = code if code is not None else code_at(SECRET, int(clock.t) // 30)
        return perform(backend=backend, verifier=verifier, secret=SECRET, sources=SOURCES, registry=BASE,
                       action=action, reason=reason, code=code, email="o@x.test", now=NOW, trigger="site", data=data)

    return backend, act


def test_a_licence_edit_is_saved_and_logged_with_old_and_new_values(env):
    backend, act = env
    out = act("licence-edit:in-mca", {"fields": {"url": "https://www.mca.gov.in/", "basis": "Published register."}})
    assert out.ok and out.message.startswith("Saved the licence of India MCA: url, basis.")
    assert backend.licence["sources"]["in-mca"]["fields"] == {"url": "https://www.mca.gov.in/", "basis": "Published register."}
    e = backend.events[-1]
    assert e | {} == {**e, "action": "licence-edit:in-mca", "subject": "source in-mca", "decision": "done", "change": "licence",
                      "reason": "licence edited: url, basis", "fields": "url, basis", "old.url": "null",
                      "new.url": '"https://www.mca.gov.in/"', "old.basis": json.dumps(IN["basis"]),
                      "new.basis": '"Published register."'}
    logged = to_event(e)  # what the decision log keeps: the owner as "owner", the values in refs
    assert logged.actor == "owner" and "o@x.test" not in json.dumps(logged.body())
    assert logged.refs["old.url"] == "null" and logged.refs["new.basis"] == '"Published register."'
    assert logged.refs["fields"] == "url, basis"


def test_a_mistake_or_a_pull_request_field_leaves_the_code_unused(env):
    backend, act = env
    for fields in ({"class": "public-domain"}, {"permissions": {"commercial": False}}, {"url": "http://x.example"},
                   {"notice_text": "<a href=x>terms</a>"}, {"click_through": True}):
        out = act("licence-edit:fi-prh", {"fields": fields}, advance=False)
        assert out.status == 400 and out.message.startswith("Nothing saved"), out.message
    assert act("licence-edit:us-co-sos", {"fields": {"url": "https://x.example"}}, advance=False).status == 400
    assert backend.licence == {} and backend.events == []
    assert act("licence-edit:fi-prh", {"fields": {"verified_by": "counsel"}}, advance=False).ok  # the same code


def test_codes_and_failures_change_nothing(env):
    backend, act = env
    assert act("licence-edit:fi-prh", {"fields": {"verified_by": "counsel"}}, code="000000").status == 403
    assert act("licence-edit:nowhere", {"fields": {"verified_by": "counsel"}}).status == 404
    assert act("licence-edit:fi-prh", {"fields": "url"}).status == 400
    assert backend.licence == {} and [(e["subject"], e["decision"]) for e in backend.events] == [("second factor", "rejected")]
    backend.events.clear()
    backend.conflict = True
    out = act("licence-edit:fi-prh", {"fields": {"verified_by": "counsel"}})
    assert out.status == 409 and backend.events[-1]["decision"] == "failed"
    backend.conflict, backend.unreadable = False, True
    assert act("licence-edit:fi-prh", {"fields": {"verified_by": "counsel"}}).status == 503 and backend.licence == {}


def test_a_corrupt_overlay_is_never_overwritten(env):
    backend, act = env
    backend.licence = None
    out = act("licence-edit:fi-prh", {"fields": {"verified_by": "counsel"}})
    assert out.status == 503 and backend.licence is None
