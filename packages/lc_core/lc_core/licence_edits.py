"""The admin's edits to a source's licence record: the runtime overlay of licence pass-through §3.2.

The registry in git (``licence_record:`` in config/sources.yaml) is the base. An admin corrects a licence URL or
statement on the Data sources page (each save with a fresh authenticator code, lc_core.owner), and the edit is
kept next to the control state as ``licence-edits.json``. Unlike the owner's source edits (lc_core.source_edits,
for the page only), this overlay is read by everything that shows a licence: the snapshot, DeDi, the API and the
site (lc_core.licence.effective).

Only the fields in lc_core.licence.EDITABLE can be changed here. ``class`` and ``permissions`` (and ``id`` and
``stated``) change what users may do, so they need a pull request, and are refused. Every save is checked by
lc_core.licence.validate with the registry's record (https URLs, length limits, no HTML, click-through needs its
terms page...), and refused whole if anything is wrong.

A field set back to the registry's value leaves the overlay; a field a pull request has copied into the registry
stops counting as "not yet copied" (lc_core.licence.not_copied) and leaves the overlay at its next save. The
history keeps each change's old and new values; the decision log records them too (lc_core.owner).

>>> base = [{"id": "fi-prh", "name": "Finland", "licence_record": {"id": "CC-BY-4.0", "name": "CC BY 4.0",
...          "url": "https://creativecommons.org/licenses/by/4.0/", "stated": True, "class": "open-attribution",
...          "permissions": {"commercial": True, "adaptation": True, "redistribution": True, "share_alike": False,
...                          "attribution": True, "indicate_changes": True, "no_endorsement": False},
...          "attribution_text": "Source: PRH, CC BY 4.0.", "verified_by": "owner", "verified_on": "2026-12-06"}}]
>>> new, changed, before, after = edit({}, base, "fi-prh", {"verified_on": "2026-12-21"}, "owner:o", "t")
>>> changed, before, after, new["sources"]["fi-prh"]["fields"]
(['verified_on'], {'verified_on': '2026-12-06'}, {'verified_on': '2026-12-21'}, {'verified_on': '2026-12-21'})
>>> edit(new, base, "fi-prh", {"class": "share-alike"}, "owner:o", "t")
Traceback (most recent call last):
...
lc_core.licence_edits.Invalid: class can't be changed here: it changes what users may do, so it needs a pull request
"""

from __future__ import annotations

import json

from . import licence
from .source_edits import Invalid as _SourceEditInvalid

EDITS_NAME = licence.OVERLAY_NAME
MAX_HISTORY = 200
HISTORY_SHOWN = 20  # per source, on the Data sources page


class Invalid(_SourceEditInvalid):
    """A licence edit that can't be accepted; nothing is written. (A kind of source edit refusal, so the owner's
    actions treat both alike: answered 400 before the code is used.)"""


def _registry_entry(registry: list, source_id: str) -> dict:
    source = next((s for s in registry if s.get("id") == source_id), None)
    if source is None:
        raise Invalid(f"there is no source {source_id}")
    if source.get(licence.KEY) is None:
        raise Invalid(f"{source.get('name') or source_id} has no licence record in the registry yet: one is added by "
                      "pull request, with its class and permissions")
    return source


def clean(fields) -> dict:
    """The submitted fields, with empty texts as None (clearing a field); fields that need a pull request, or aren't
    licence fields, are refused."""
    if not isinstance(fields, dict):
        raise Invalid("fields must be an object")
    needs_pr = [k for k in licence.NEEDS_PR if k in fields]
    if needs_pr:
        it = "it changes" if len(needs_pr) == 1 else "they change"
        raise Invalid(f"{', '.join(needs_pr)} can't be changed here: {it} what users may do, so "
                      f"{'it needs' if len(needs_pr) == 1 else 'they need'} a pull request")
    unknown = sorted(set(fields) - set(licence.EDITABLE))
    if unknown:
        raise Invalid(f"these aren't licence fields that can be edited here: {', '.join(unknown)}")
    out = {}
    for key, value in fields.items():
        if isinstance(value, str):
            value = value.strip() or None
        out[key] = value
    return out


def stored(overlay: dict, source_id: str) -> dict:
    return dict(((overlay or {}).get("sources") or {}).get(source_id, {}).get("fields") or {})


def edit(overlay: dict, registry: list, source_id: str, fields, actor: str, now: str) -> tuple:
    """(new overlay, changed field names, before, after): ``fields`` laid over the source's licence as it shows now.
    ``before`` and ``after`` hold the changed fields' old and new values. Raises Invalid; writes nothing."""
    source = _registry_entry(registry, source_id)
    fields = clean(fields)
    if not fields:
        raise Invalid("nothing changed")
    try:
        base = licence.validate(source[licence.KEY], source_id)
    except licence.LicenceError as exc:
        raise Invalid(f"the registry's licence record is wrong, so it must be fixed by pull request first ({exc})")
    current = licence.effective(source_id, registry, overlay)
    # The source's own earlier edits that still apply, then this one; fields that need a pull request never apply.
    earlier = {k: v for k, v in stored(overlay, source_id).items() if k in licence.EDITABLE}
    if current == base:
        earlier = {}  # its earlier edits don't apply (they made an invalid record): start again from the registry
    try:
        result = licence.overlaid(source[licence.KEY], {**earlier, **fields}, source_id)
    except licence.LicenceError as exc:
        raise Invalid(str(exc).removeprefix(f"source {source_id}: ")) from None
    changed = [k for k in licence.EDITABLE if k in fields and result[k] != current[k]]
    if not changed:
        raise Invalid("nothing changed")
    new = json.loads(json.dumps(overlay or {}))
    sources = new.setdefault("sources", {})
    keep = {k: result[k] for k in licence.EDITABLE if result[k] != base[k]}  # what still differs from the registry
    if keep:
        sources[source_id] = {"fields": keep, "edited_by": actor, "edited_at": now}
    else:
        sources.pop(source_id, None)  # all back to the registry's values
    before, after = {k: current[k] for k in changed}, {k: result[k] for k in changed}
    history = (new.get("history") or [])[-(MAX_HISTORY - 1):]
    history.append({"at": now, "by": actor, "source": source_id, "change": "licence-edit", "before": before,
                    "after": after})
    new["history"] = history
    return new, changed, before, after


def history(overlay: dict, source_id: str, limit: int = HISTORY_SHOWN) -> list:
    """A source's licence edits, newest first: [{at, by, field, old, new}], one per changed field."""
    out = []
    for entry in reversed((overlay or {}).get("history") or []):
        if not isinstance(entry, dict) or entry.get("source") != source_id:
            continue
        before, after = entry.get("before") or {}, entry.get("after") or {}
        for key in sorted(set(before) | set(after), key=lambda k: licence.EDITABLE.index(k) if k in licence.EDITABLE else 99):
            out.append({"at": entry.get("at"), "by": entry.get("by"), "field": key, "old": before.get(key),
                        "new": after.get(key)})
    return out[:limit]
