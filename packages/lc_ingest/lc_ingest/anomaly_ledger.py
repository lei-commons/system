"""A source's private anomaly ledger: every trace of lc_ingest.repair's screen, kept beside the source's store
(owner, 2026-12-26: "ALL anomalies MUST BE clearly traced with reasons for fixer and me (as admin) to analyze").

Written in the store's own prefix, so it has the store's retention and goes with a trial's store when the trial ends:

- ``anomalies/latest.jsonl``: the latest day's traces, one per line: the publication, directory ID, register
  number, kind, field, action (repaired field / withheld field / anomalous record), reason, rule, mode (``enforce``,
  or ``measure``: what production would have done; nothing was changed), the first and last day the record showed
  the kind, and the offending value only for date and name-shape kinds (cut to 60 characters; never contact
  details, never an address). A source read in several files a day (parts, regions) keeps every file's lines of
  that day; a new day replaces them. At most MAX_LINES lines; the rest are counted (``linesDropped``).
- ``anomalies/summary.json``: the latest day's counts, over its runs, by kind and action with each kind's reason,
  first and last day and up to 10 example lines; the withheld fields; the anomalous share; each run's own counts
  (``runs``); and a per-day history (HISTORY_DAYS). The admin pages read this, never the whole ledger.

A store without these methods (a test's) keeps the ledger in memory only.
"""

from __future__ import annotations

import json
import os
from datetime import date

from lc_core.trial_checks import REASONS

LINES = "anomalies/latest.jsonl"
SUMMARY = "anomalies/summary.json"
MAX_LINES = 200_000   # Cloud Run's disk is memory; a source this anomalous is over max_anomalous_pct anyway
HISTORY_DAYS = 90
EXAMPLES = 10


def _add(into: dict, more: dict) -> dict:
    for k, v in (more or {}).items():
        into[k] = into.get(k, 0) + v
    return into


def _total(runs: dict, key: str) -> dict:
    out = {}
    for r in runs.values():
        _add(out, r.get(key))
    return dict(sorted(out.items()))


class AnomalyLedger:
    def __init__(self, store, today: date, mode: str, work_dir: str, publish: str = ""):
        self.store, self.today, self.mode, self.publish = store, today.isoformat(), mode, publish
        self.path = os.path.join(work_dir, "anomalies.jsonl")
        self.lines = self.dropped = 0
        self.previous = self._read_json(SUMMARY) or {}
        self._same_day = self.previous.get("at") == self.today
        self._first, carried = self._previous_lines()
        self._file = open(self.path, "w", encoding="utf-8")
        for line in carried:  # the day's other files' lines stay
            self._write(line)

    def _read_json(self, name):
        try:
            return self.store.read_json(name) if hasattr(self.store, "read_json") else None
        except Exception:  # noqa: BLE001 - unreadable: every kind and record starts again today
            return None

    def _previous_lines(self):
        """(directoryId, kind) -> first day from the previous ledger, and the lines of the day's other files."""
        if not hasattr(self.store, "read_text"):
            return {}, []
        try:
            text = self.store.read_text(LINES) or ""
        except Exception:  # noqa: BLE001
            return {}, []
        first, carried = {}, []
        for line in text.splitlines():
            try:
                trace = json.loads(line)
            except ValueError:
                continue
            first[(trace.get("directoryId"), trace.get("kind"))] = trace.get("firstSeen")
            if self._same_day and trace.get("publish") != self.publish:
                carried.append(trace)
        return first, carried

    def _write(self, line: dict) -> None:
        if self.lines >= MAX_LINES:
            self.dropped += 1
            return
        self._file.write(json.dumps(line, sort_keys=True) + "\n")
        self.lines += 1

    def add(self, trace: dict) -> None:
        first = self._first.get((trace.get("directoryId"), trace.get("kind"))) or self.today
        self._write({**trace, "publish": self.publish, "mode": self.mode, "firstSeen": first, "lastSeen": self.today})

    def finish(self, screen, publish: str = None) -> dict:
        """Write the ledger and its summary. Returns this run's counts with each kind's reason and first day, the
        mode, and ``newKinds`` (kinds the source didn't show in its previous run)."""
        self._file.close()
        publish = publish or self.publish
        s = screen.summary()
        run = {"publish": publish, "records": s["checked"], "anomalousRecords": s["anomalousRecords"],
               "anomalousPct": s["anomalousPct"], "withheldFields": s["withheldFields"], "passed": s["passed"],
               "kinds": {kind: {"actions": actions, "examples": screen.examples.get(kind, [])}
                         for kind, actions in s["actions"].items()}}
        runs = {k: v for k, v in (self.previous.get("runs") or {}).items() if self._same_day and k != publish}
        runs[publish] = run
        before = self.previous.get("kinds") or {}
        kinds = {}
        for r in runs.values():
            for kind, k in r["kinds"].items():
                into = kinds.setdefault(kind, {"actions": {}, "examples": [], "reason": REASONS.get(kind, kind),
                                               "firstSeen": (before.get(kind) or {}).get("firstSeen") or self.today,
                                               "lastSeen": self.today})
                _add(into["actions"], k["actions"])
                into["examples"] = (into["examples"] + k["examples"])[:EXAMPLES]
        for k in kinds.values():
            k["count"] = sum(k["actions"].values())
        records = sum(r["records"] for r in runs.values())
        anomalous = sum(r["anomalousRecords"] for r in runs.values())
        history = dict(self.previous.get("history") or {})
        history[self.today] = {"records": records, "anomalousRecords": anomalous,
                               "kinds": {k: v["count"] for k, v in kinds.items()}}
        summary = {"at": self.today, "mode": self.mode, "records": records, "anomalousRecords": anomalous,
                   "anomalousPct": round(100.0 * anomalous / records, 3) if records else 0.0,
                   "withheldFields": _total(runs, "withheldFields"), "passed": _total(runs, "passed"),
                   "kinds": kinds, "runs": runs, "lines": self.lines, "linesDropped": self.dropped,
                   "history": dict(sorted(history.items())[-HISTORY_DAYS:])}
        if hasattr(self.store, "write_file") and hasattr(self.store, "write_json"):
            self.store.write_file(LINES, self.path, "application/x-ndjson")
            self.store.write_json(SUMMARY, summary)
        os.remove(self.path)
        new = sorted(set(run["kinds"]) - set(before)) if self.previous else []
        return {**run, "mode": self.mode, "newKinds": new,
                "kinds": {kind: {**k, "reason": kinds[kind]["reason"], "firstSeen": kinds[kind]["firstSeen"]}
                          for kind, k in run["kinds"].items()},
                "firstSeen": {kind: k["firstSeen"] for kind, k in kinds.items()}}
