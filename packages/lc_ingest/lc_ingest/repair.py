"""Screening every record before it is published: one rule for every source, on trial or in production
(owner, 2026-12-26: "Any record going into production, anomaly or field accuracy measurement MUST BE strictly
enforced ... ONLY if, finally, the record CANNOT be promoted, mark as anomalous record").

Each detector passes the record, repairs a field, withholds a field (leaves it blank, with its reason) or marks the
record anomalous (never published; kept in the source's private anomaly ledger, lc_ingest.anomaly_ledger). Field
fixes come first; a record is anomalous only when its required fields still fail:

- dates (``fields``): a date written as a date-time or as YYYYMMDD is rewritten as YYYY-MM-DD (repaired); one that
  can't be read, is after the run's day or before 1600 is withheld, and so is a dissolution date before the
  incorporation date;
- contact-like values (``fields``, and the legal name again in ``record``): the part of a field that looks like an
  email address or a phone number is withheld, so it is never published. A run of digits that is the record's own
  register number isn't one: numbered companies ("084 013 310 PTY LTD", an Australian company named by its number)
  keep their names (the production replay of 2026-12-26 found 6,730 legal names withheld this way);
- lost apostrophes (``fields``): a name whose apostrophe the source holds as the replacement character
  ("Tina\ufffds Restaurant", 1,917 Connecticut names) gets it back where only an apostrophe fits (before s, t, d,
  m, ll, ve, "re" after they/we/you; O\ufffdBrien); any other replacement character still makes the name unusable;
- the legal name (``record``, after any ``prepare`` hook, which may supply it): longer than 250 characters, its
  spaces are collapsed, or, if the source joined several names, it is split (the first is the legal name, the
  others go to otherNames); else it is published as registered, counted ``passed: long name as registered``, up to
  what the directory's name index can hold (NAME_BYTES_MAX; past it the record is anomalous). A name of digits
  ("6017991", "18-30") is published as registered too, counted ``passed: name of digits as registered`` (both:
  owner, 2026-12-29). Empty or a single character, with neither letters nor digits ("---") or with undecodable
  characters: anomalous. A name holding a web address is the registered name ("WWW.CRICKET.COM.AU PTY LTD"):
  published as registered (owner, 2026-12-27: "publish web-address names"), counted ``passed: name holding a web
  address``;
- required fields (``record``): a usable legal name, a directory ID, and a jurisdiction or country;
- repeats (``record``): a directory ID already written is anomalous (the first record is kept); so is a record with
  the same name, country, postcode and register number (or neither has one) as an earlier record, unless it is
  already flagged as a possible duplicate and kept apart (constitution Article 4.2). The same name, country and
  postcode with a different register number is a distinct entity: passed, counted ``passed: distinct numbers``.

``scope="run"`` (a trial) tracks repeats across the whole run; ``scope="shard"`` (production, the runner's diff
step) within each shard, so memory stays bounded: a directory ID always lives in one shard, so repeated IDs are
always found, but the same name under two directory IDs is found only when both land in the same shard.

Every trace carries the directory ID, the register number, the kind, the field, the action, the reason (lc_core.
trial_checks.REASONS) and the rule; the offending value only for date and name-shape kinds, cut to 60 characters,
and never when it looks like contact details. Never an address.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from datetime import date

from lc_core.trial_checks import (ANOMALOUS, CONTACT, DATE_FIELDS, EXAMPLE_CHARS, EXAMPLE_KINDS, LONG_NAME, PASSED,
                                  REASONS, REPAIRED, REPEATED_ID, REQUIRED, SAME_NAME, WITHHELD)

EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[a-z]{2,}", re.I)
PHONE = re.compile(r"(?:\+|\b00)\d[\d ()-]{7,}\d|\b0\d{2,4}[ -]?\d{3,4}[ -]?\d{3,4}\b")
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
DATE_TIME = re.compile(r"(\d{4}-\d{2}-\d{2})[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?")
COMPACT_DATE = re.compile(r"(\d{4})(\d{2})(\d{2})")
WEB = re.compile(r"https?://|www\.", re.I)
# How sources join several names into one field: ";", "|", " / ", and the Spanish " Y/O " ("and/or": a Colombian
# name listing a company's other names, 2026-12-28). Only names over 250 characters are ever split.
JOINED = re.compile(r"\s*(?:;|\|| / )\s*|\s+Y/O\s+", re.I)
NOT_CONTACT = ("registrationNumber", "directoryId", "lei", "industryCodes")  # numbers that may look like phones
EXAMPLES_KEPT = 10  # per kind, for the admin pages (the check-in row shows 3)


# "re" only after they, we and you: elsewhere a replacement character before "re" is a lost accented letter (the
# French -ière, -ère: "Larivi\ufffdre" is Larivière, never Larivi're; ODBus, 2026-12-28).
APOSTROPHE = re.compile(r"(?<=[A-Za-z])\ufffd(?=(?:s|t|d|m|ll|ve)\b)|(?:(?<=\bthey)|(?<=\bwe)|(?<=\byou))\ufffd(?=re\b)"
                        r"|(?<=\b[OD])\ufffd(?=[A-Z])", re.I)


def own_numbers(record: dict) -> frozenset:
    """The digits of the record's own register number: never contact data, even when shaped like a phone number."""
    digits = re.sub(r"\D", "", str(record.get("registrationNumber") or ""))
    return frozenset([digits]) if len(digits) >= 6 else frozenset()


def contact_like(text, own=frozenset()) -> bool:
    """An email address, or a phone-shaped run of digits that isn't one of ``own`` (own_numbers)."""
    if not isinstance(text, str):
        return False
    if EMAIL.search(text):
        return True
    return any(re.sub(r"\D", "", m.group(0)) not in own for m in PHONE.finditer(text))


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from strings(v)


def name_of(record: dict) -> str:
    return " ".join(str(record.get("legalName") or "").split())


# The longest legal name published, in UTF-8 bytes. The directory's btree index on the whole lower-cased name
# (lc_directory.load.INDEXES) refuses a value over about 2,700 bytes, and one such name would fail the load for every
# record. Nothing near it is a name: it is a mapper reading the wrong column.
NAME_BYTES_MAX = 2500


def has_letters(name: str) -> bool:
    return any(c.isalpha() for c in name)


def name_kinds(name: str) -> list:
    """What makes a legal name unusable (lc_core.trial_checks kinds); a long name is handled apart. A name of digits
    is the registered name; one with neither letters nor digits is a placeholder."""
    found = []
    if len(name) < 2:
        found.append("name shorter than 2 characters")
    if name and not any(c.isalpha() or c.isdigit() for c in name):
        found.append("name without letters")
    if "\ufffd" in name:
        found.append("name with undecodable characters (wrong encoding?)")
    return found


def usable_name(name: str) -> bool:
    """A name good enough to be chosen over another (the first of several joined names, a register's second name
    column): with letters and of ordinary length. Stricter than what is published as registered."""
    return not name_kinds(name) and has_letters(name) and len(name) <= 250


def indexable(name: str) -> bool:
    return max(len(name.encode("utf-8")), len(name.lower().encode("utf-8"))) <= NAME_BYTES_MAX


def _read_date(value):
    try:
        return date.fromisoformat(value) if ISO_DATE.fullmatch(str(value)) else None
    except ValueError:
        return None


def _reformat_date(value):
    """An unambiguous other way of writing a date, as YYYY-MM-DD, or None."""
    text = str(value).strip()
    m = DATE_TIME.fullmatch(text)
    if m and _read_date(m.group(1)):
        return m.group(1)
    m = COMPACT_DATE.fullmatch(text)
    if m and _read_date(f"{m.group(1)}-{m.group(2)}-{m.group(3)}"):
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def _without_contact(value, own=frozenset()):
    """The value with every contact-like part removed, and how many parts went."""
    if isinstance(value, str):
        return (None, 1) if contact_like(value, own) else (value, 0)
    if isinstance(value, dict):
        out, gone = {}, 0
        for k, v in value.items():
            kept, n = _without_contact(v, own)
            gone += n
            if kept not in (None, "", [], {}):
                out[k] = kept
        return out, gone
    if isinstance(value, (list, tuple)):
        out, gone = [], 0
        for v in value:
            kept, n = _without_contact(v, own)
            gone += n
            if kept not in (None, "", [], {}):
                out.append(kept)
        return out, gone
    return value, 0


def _key(*parts) -> int:
    return int.from_bytes(hashlib.blake2b("|".join(parts).encode(), digest_size=8).digest(), "big")


class Screen:
    """Screens records: ``fields`` (as each record is mapped) then ``record`` (just before it is written). Counts go
    to ``counts`` as "<action>: <kind>" (``passed: <rule>`` for a record passed on purpose), each trace to ``sink``
    (the anomaly ledger), and up to EXAMPLES_KEPT traces per kind to ``examples``. ``found``: the kinds the last
    record showed, before any fix."""

    def __init__(self, today: date, scope: str = "run", sink=None, counts: Counter = None):
        self.today, self.scope, self.sink = today, scope, sink
        self.counts = counts if counts is not None else Counter()
        self.withheld_fields = Counter()
        self.examples = {}
        self.checked = self.anomalous = 0
        self.found = set()
        self._name_withheld = False
        self._ids, self._names, self._numbers = set(), set(), set()

    def new_shard(self) -> None:
        if self.scope == "shard":
            self._ids, self._names, self._numbers = set(), set(), set()

    def _trace(self, record: dict, kind: str, field: str, action: str, rule: str, value=None) -> None:
        if action == PASSED:
            self.counts[f"passed: {rule}"] += 1
            return
        self.counts[f"{action}: {kind}"] += 1
        self.found.add(kind)
        if action == WITHHELD:
            self.withheld_fields[field] += 1
        trace = {"directoryId": record.get("directoryId"), "registrationNumber": str(record.get("registrationNumber") or "")[:40],
                 "kind": kind, "field": field, "action": action, "reason": REASONS.get(kind, kind), "rule": rule}
        if value is not None and kind in EXAMPLE_KINDS and not contact_like(str(value)):
            text = str(value)[:EXAMPLE_CHARS]
            if not contact_like(text):
                trace["value"] = text
        examples = self.examples.setdefault(kind, [])
        if len(examples) < EXAMPLES_KEPT:
            examples.append(trace)
        if self.sink is not None:
            self.sink(trace)

    def fields(self, record: dict) -> dict:
        """Field-level fixes: dates repaired or withheld, contact-like parts withheld. Returns a new dict if any."""
        self.found = set()
        self._name_withheld = False
        fixed = dict(record)
        for field in DATE_FIELDS:
            value = fixed.get(field)
            if not value:
                continue
            day = _read_date(value)
            if day is None:
                again = _reformat_date(value)
                if again:
                    self._trace(record, f"{field} not a date", field, REPAIRED, "rewritten as YYYY-MM-DD", value)
                    fixed[field], day = again, _read_date(again)
                else:
                    self._trace(record, f"{field} not a date", field, WITHHELD, "no date format could read it", value)
                    del fixed[field]
                    continue
            if day > self.today:
                self._trace(record, f"{field} in the future", field, WITHHELD, f"after {self.today.isoformat()}", value)
                del fixed[field]
            elif day.year < 1600:
                self._trace(record, f"{field} before 1600", field, WITHHELD, "before 1600-01-01", value)
                del fixed[field]
        started, ended = fixed.get("incorporationDate"), fixed.get("dissolutionDate")
        if started and ended and ended < started:
            self._trace(record, "dissolved before incorporated", "dissolutionDate", WITHHELD,
                        "the dissolution date is withheld, the incorporation date kept", f"{ended} (incorporated {started})")
            del fixed["dissolutionDate"]
        for key in ("legalName", "otherNames"):
            value = fixed.get(key)
            texts = [value] if isinstance(value, str) else value if isinstance(value, list) else []
            if any(isinstance(t, str) and APOSTROPHE.search(t) for t in texts):
                was = next(t for t in texts if isinstance(t, str) and APOSTROPHE.search(t))
                self._trace(record, "name with undecodable characters (wrong encoding?)", key, REPAIRED,
                            "a lost apostrophe restored", was)
                fixed[key] = (APOSTROPHE.sub("'", value) if isinstance(value, str)
                              else [APOSTROPHE.sub("'", t) if isinstance(t, str) else t for t in value])
        own = own_numbers(record)
        for key in [k for k in fixed if k not in NOT_CONTACT]:
            kept, gone = _without_contact(fixed[key], own)
            if gone:
                self._trace(record, CONTACT, key, WITHHELD, "email or phone number pattern")
                self._name_withheld = self._name_withheld or (key == "legalName" and kept in (None, "", [], {}))
                if kept in (None, "", [], {}):
                    del fixed[key]
                else:
                    fixed[key] = kept
        return fixed

    def record(self, record: dict):
        """Record-level checks, after the field fixes: the record to write (its name perhaps repaired), or None if it
        is anomalous."""
        self.checked += 1
        record = dict(record)
        reasons = []
        raw = record.get("legalName")
        if contact_like(str(raw or ""), own_numbers(record)):  # e.g. a name a prepare hook supplied
            self._trace(record, CONTACT, "legalName", WITHHELD, "email or phone number pattern")
            record.pop("legalName", None)
            self._name_withheld = True
        if self._name_withheld:
            reasons.append((REQUIRED, "legalName", "the legal name was withheld (contact-like value)", None))
        self._name_withheld = False
        name = name_of(record)
        if len(str(raw or "")) > 250 and "legalName" in record:
            if len(name) <= 250:
                self._trace(record, LONG_NAME, "legalName", REPAIRED, "spaces collapsed", raw)
                record["legalName"] = name
            else:
                parts = [p for p in JOINED.split(name) if p]
                if len(parts) > 1 and usable_name(parts[0]):
                    self._trace(record, LONG_NAME, "legalName", REPAIRED, "joined names split; the others kept as other names", raw)
                    others = [o for o in list(record.get("otherNames") or []) + parts[1:] if o != parts[0]]
                    record["legalName"], name = parts[0], parts[0]
                    if others:
                        record["otherNames"] = list(dict.fromkeys(others))
                elif indexable(name):
                    if raw != name:
                        self._trace(record, LONG_NAME, "legalName", REPAIRED, "spaces collapsed", raw)
                        record["legalName"] = name
                else:
                    reasons.append((LONG_NAME, "legalName", f"over {NAME_BYTES_MAX} bytes, more than the directory can index", name))
        if "legalName" in record or not reasons:
            for kind in name_kinds(name):
                reasons.append((kind, "legalName", "the legal name is required", name))
        if not record.get("directoryId"):
            reasons.append((REQUIRED, "directoryId", "no directory ID", None))
        if not (record.get("legalJurisdiction") or (record.get("legalAddress") or {}).get("country")):
            reasons.append((REQUIRED, "legalJurisdiction", "neither a jurisdiction nor a country", None))
        if not reasons:
            reasons = self._repeats(record, name)
        if not reasons and WEB.search(name):
            self._trace(record, "name holding a web address", "legalName", PASSED, "name holding a web address")
        if not reasons and len(name) > 250:
            self._trace(record, LONG_NAME, "legalName", PASSED, "long name as registered")
        if not reasons and not has_letters(name):
            self._trace(record, "name without letters", "legalName", PASSED, "name of digits as registered")
        if reasons:
            for kind, field, rule, value in reasons:
                self._trace(record, kind, field, ANOMALOUS, rule, value)
            self.anomalous += 1
            return None
        return record

    def _repeats(self, record: dict, name: str) -> list:
        directory_id = record["directoryId"]
        if directory_id in self._ids:
            return [(REPEATED_ID, "directoryId", "the first record with this ID is kept", None)]
        address = record.get("legalAddress") or {}
        where = (name.casefold(), str(address.get("country") or ""), str(address.get("postalCode") or ""))
        same_name, same_number = _key(*where), _key(*where, str(record.get("registrationNumber") or ""))
        flagged = any(str(label).startswith("possible-duplicate:") for label in record.get("labels") or [])
        if same_number in self._numbers and not flagged:
            return [(SAME_NAME, "legalName", "the first record is kept", None)]
        if same_number in self._numbers:
            self._trace(record, SAME_NAME, "legalName", PASSED, "flagged as a possible duplicate (Article 4.2)")
        elif same_name in self._names:
            self._trace(record, SAME_NAME, "legalName", PASSED, "distinct numbers")
        self._ids.add(directory_id)
        self._names.add(same_name)
        self._numbers.add(same_number)
        return []

    def summary(self) -> dict:
        """What the screen did, by kind and action: counts only (the traces go to the ledger)."""
        actions = {}
        for key, n in self.counts.items():
            action, _, kind = key.partition(": ")
            if action != PASSED:
                actions.setdefault(kind, {})[action] = actions.get(kind, {}).get(action, 0) + n
        return {"actions": actions, "passed": {k[8:]: v for k, v in self.counts.items() if k.startswith("passed: ")},
                "withheldFields": dict(self.withheld_fields), "checked": self.checked, "anomalousRecords": self.anomalous,
                "anomalousPct": round(100.0 * self.anomalous / self.checked, 3) if self.checked else 0.0}
