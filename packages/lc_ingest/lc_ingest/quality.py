"""How good a source's data is: measured on every record a trial run maps (owner, 2026-11-22).

A source on trial (config/sources.yaml pipeline stage) runs into its own store and stays out of the snapshot
until it is promoted. Each trial run measures what it mapped and screens every record exactly as production does
(lc_ingest.repair; owner, 2026-12-26), and reports it three ways:
- the ``quality`` event: how many records, how full each field is, the status words and whether config/status.yaml
  maps them, legal forms, the shapes of registration numbers, why rows were skipped, and per anomaly kind how many
  records showed it and what the screen did (fields repaired or withheld, records anomalous), with the anomalous
  share and up to 3 examples per kind. The system's logs are no longer read in public (the status report runs from
  the private status repository), but the event still holds counts, register vocabulary and those few examples
  only: an example has the directory ID, the register number, the field and the rule, and the offending value only
  for a date or a name shape (cut to 60 characters); never a contact-like value, never an address;
- ``trial-report.json`` beside the store (private, for the admin page and the daily check-in): the same, a small
  sample of records to read, and ``anomalyFirstSeen``, the day each kind first appeared, carried from run to run
  (lc_ingest.anomaly_ledger), for the fix window (lc_core.trial_checks);
- the anomaly ledger (lc_ingest.anomaly_ledger): every trace, for the fixer and the owner.

The anomalies are counted on each record as the source gave it, before any fix. The promotion checklist is in
docs/source-trials.md; its automatic part is lc_core.trial_checks.

A source whose numbers legitimately come in more than one shape declares its schemes (config/sources.yaml
pipeline ``number_schemes``, full-match patterns): the report then also counts the numbers per scheme
(``numberSchemes``, the first scheme a number matches, and "(none)") and the share matching any (``schemeShare``).
"""

from __future__ import annotations

import random
import re
from collections import Counter
from datetime import date

from .repair import Screen

FIELDS = ("legalName", "otherNames", "legalForm", "legalJurisdiction", "registrationNumber", "legalStatus",
          "incorporationDate", "dissolutionDate", "industryCodes", "website", "lei")
ADDRESS_FIELDS = ("addressLines", "city", "region", "postalCode", "country")
TOP = 20
DISTINCT_CAP = 2000          # vocabularies (status words, forms) beyond this are counted as "(other)"
SAMPLE = 25
EXAMPLES = 3                 # per kind, in the event and the check-in's row
EXAMPLE_FIELDS = ("directoryId", "registrationNumber", "field", "action", "rule", "value")


NO_SCHEME = "(none)"         # the numbers matching no declared scheme (lc_core.sources.NO_SCHEME)


def _shape(number: str) -> str:
    """A registration number's shape: digits as 9, letters (any alphabet: "ü" too) as A, the rest kept ("12-3456" is
    99-9999)."""
    return re.sub(r"[^\W\d_]", "A", re.sub(r"\d", "9", number))[:24]


def _bump(counter: Counter, key) -> None:
    key = str(key)
    if key in counter or len(counter) < DISTINCT_CAP:
        counter[key] += 1
    else:
        counter["(other)"] += 1


def _pct(part: int, whole: int) -> float:
    return round(100.0 * part / whole, 1) if whole else 0.0


class Quality:
    """Feed it every mapped record (``add``); ``summary`` for the log, ``report`` for the store. ``screen``
    (lc_ingest.repair.Screen) is made for the whole run unless given; the runner points its sink at the ledger.
    ``schemes``: the source's declared registration-number schemes, {name: full-match pattern}, if any."""

    def __init__(self, source: str, statuses=None, today: date = None, seed: int = 0, screen: Screen = None,
                 schemes: dict = None):
        self.source, self.statuses, self.today = source, statuses, today or date.today()
        self.schemes = [(name, re.compile(pattern)) for name, pattern in (schemes or {}).items()]
        self.scheme_counts = Counter({name: 0 for name, _ in self.schemes})
        self.screen = screen or Screen(self.today, scope="run")
        self.records = 0
        self.fill, self.address = Counter(), Counter()
        self.status_words, self.forms, self.countries, self.shapes = Counter(), Counter(), Counter(), Counter()
        self.anomalies = Counter()
        self.unmapped = 0
        self._rng = random.Random(seed)
        self.sample = []

    def add(self, record: dict):
        """Measure one record as mapped and screen it; returns the record as it would be published, or None if it
        is anomalous."""
        self.records += 1
        n = self.records
        for field in FIELDS:
            if record.get(field) not in (None, "", [], {}):
                self.fill[field] += 1
        address = record.get("legalAddress") or {}
        for field in ADDRESS_FIELDS:
            if address.get(field):
                self.address[field] += 1
        word = record.get("legalStatus")
        _bump(self.status_words, word if word else "(none)")
        if self.statuses is not None and word and not self.statuses.category(self.source, word)[1]:
            self.unmapped += 1
        if record.get("legalForm"):
            _bump(self.forms, record["legalForm"])
        _bump(self.countries, address.get("country") or "(none)")
        if record.get("registrationNumber"):
            number = str(record["registrationNumber"])
            _bump(self.shapes, _shape(number))
            if self.schemes:
                self.scheme_counts[next((name for name, p in self.schemes if p.fullmatch(number)), NO_SCHEME)] += 1
        kept = self.screen.record(self.screen.fields(record))
        for kind in self.screen.found:
            self.anomalies[kind] += 1
        # Reservoir sample: every record equally likely, the same records for the same input.
        if len(self.sample) < SAMPLE:
            self.sample.append(record)
        else:
            j = self._rng.randrange(n)
            if j < SAMPLE:
                self.sample[j] = record
        return kept

    def summary(self, counts=None) -> dict:
        """Counts, register vocabulary and a few examples per kind: what the ``quality`` event carries."""
        n = self.records
        screened = self.screen.summary()
        numbers = sum(self.scheme_counts.values())
        schemes = {"numberSchemes": {**{name: self.scheme_counts[name] for name, _ in self.schemes},
                                     NO_SCHEME: self.scheme_counts[NO_SCHEME]},
                   "schemeShare": _pct(numbers - self.scheme_counts[NO_SCHEME], numbers)} if self.schemes else {}
        return {
            "records": n,
            "skipped": {k.split(": ", 1)[1]: v for k, v in (counts or {}).items() if k.startswith("skipped: ")},
            "fill": {f: _pct(self.fill[f], n) for f in FIELDS if self.fill[f]},
            "addressFill": {f: _pct(self.address[f], n) for f in ADDRESS_FIELDS if self.address[f]},
            "statusWords": self.status_words.most_common(TOP),
            "statusUnmapped": self.unmapped if self.statuses is not None else None,  # None: the map couldn't be read
            "legalForms": self.forms.most_common(TOP),
            "countries": self.countries.most_common(10),
            "numberShapes": self.shapes.most_common(5),
            "mainShapeShare": _pct(self.shapes.most_common(1)[0][1], sum(self.shapes.values())) if self.shapes else 0.0,
            **schemes,
            "anomalies": dict(self.anomalies.most_common()),
            "actions": screened["actions"],
            "passed": screened["passed"],
            "withheldFields": screened["withheldFields"],
            "anomalousRecords": screened["anomalousRecords"],
            "anomalousPct": round(100.0 * screened["anomalousRecords"] / n, 3) if n else 0.0,
            "examples": {kind: [{k: e[k] for k in EXAMPLE_FIELDS if k in e} for e in found[:EXAMPLES]]
                         for kind, found in sorted(self.screen.examples.items())},
        }

    def report(self, counts=None, publish: str = "", first_seen: dict = None) -> dict:
        """The summary, each kind's first day and a sample of records, for the admin page (private)."""
        return {"source": self.source, "publish": publish, "at": self.today.isoformat(), **self.summary(counts),
                "anomalyFirstSeen": first_seen if first_seen is not None
                else {kind: self.today.isoformat() for kind in sorted(self.anomalies)},
                "sample": self.sample}
