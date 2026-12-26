"""The anomaly impact replay: what enforcing the anomaly rules would do to the data already in production
(owner, 2026-12-26: before ``anomalies_in_production: enforce``, know exactly what the rules would do to every
production source's existing records: how many records would lose which field, how many would be anomalous and not
published, per source, why, with examples).

A one-off job (``anomaly-impact``, ``python -m lc_ingest.impact``) in the ingest-bulk image. For every production
source's entity store (config/sources.yaml, stage production; relationship stores have no names or dates and are
skipped, as the runner skips them) it reads the manifest and the 256 record shards one at a time, streaming each
shard line by line, and runs lc_ingest.repair's ``Screen`` exactly as the runner's diff step does in ``enforce``
mode: ``Screen(today, scope="shard")``, ``new_shard()`` per shard, ``screen.record(screen.fields(record))`` per
record. Nothing is written back: the stores are read through ``StoreReader``, which has no way to write, and the job's
identity can only read the data bucket (infra/terraform/iam.tf, ``impact``). Tombstones (``merged:`` records,
lc_core.tombstone) are counted apart: no run ever screens them.

Reports go to their own bucket (LC_IMPACT_BUCKET), under the day: ``<day>/sources/<source>.json`` (one source's
detail: counts by kind and action with each kind's reason and up to 10 examples, the fields repaired or withheld,
the records passed by the distinct-numbers rule, and whether the source would be held over ``max_anomalous_pct``)
and ``<day>/summary.json`` (every source's counts and up to 3 examples per kind, and the whole directory's total).
Examples follow lc_ingest.repair's value rules: the directory ID, the register number, the kind, field, action,
reason and rule, and the offending value only for date and name-shape kinds, cut to 60 characters, never when it
looks like contact details, never an address. A rerun the same day overwrites that day's reports.

Cloud Run job tasks split the sources between them (CLOUD_RUN_TASK_INDEX of CLOUD_RUN_TASK_COUNT): every task
reads the manifests and assigns the stores the same way, largest first to the least-loaded task. Each logs one
``impact`` event per source (counts only); the task that finds every source's report of this execution written
writes the summary and logs ``impact-done`` (once: a marker object is created only if absent).

The job checks the owner's control state before each store (component ``job:anomaly-impact``) and needs no
internet: it runs on the sealed jobs network and talks to Cloud Storage only. See docs/anomaly-impact.md.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import sys
import time
from collections import Counter
from datetime import date

from lc_core.tombstone import is_tombstone
from lc_core.trial_checks import REASONS, REPAIRED, WITHHELD

from .repair import Screen
from .store import FORMAT, SHARDS

JOB = "anomaly-impact"
COMPONENT = f"job:{JOB}"
SUMMARY_EXAMPLES = 3  # per kind in summary.json; the source's own report keeps repair.EXAMPLES_KEPT


def log(record: dict) -> None:
    print(json.dumps(record, sort_keys=True), flush=True)


def entity_stores(registry: list) -> tuple:
    """(stores, skipped): every production source's entity store as {source, label, store}, in registry order, and
    the stores left out with why (relationship stores; sources on trial keep no store)."""
    stores, skipped = [], []
    for p in registry:
        if p["stage"] != "production":
            skipped.append({"source": p["id"], "store": p["store"], "why": "on trial: no production store"})
            continue
        stores.append({"source": p["id"], "label": p["label"], "store": p["store"]})
        if p.get("relationships"):
            skipped.append({"source": p["id"], "store": p["relationships"],
                            "why": "relationships: no names or dates, never screened"})
    return stores, skipped


class StoreReader:
    """One store, read only: its manifest and its record shards, streamed. It has no method that writes."""

    def __init__(self, bucket, prefix: str):
        self._bucket, self._prefix = bucket, prefix

    def manifest(self):
        """The store's manifest, or None if it has none in the current format (a store that would be rebuilt)."""
        blob = self._bucket.blob(f"{self._prefix}/manifest.json")
        if not blob.exists():
            return None
        manifest = json.loads(blob.download_as_bytes())
        return manifest if manifest.get("format") == FORMAT else None

    def records(self, n: int):
        """Shard ``n``'s records, one at a time (only its compressed bytes are held), in stored order."""
        blob = self._bucket.blob(f"{self._prefix}/records/{n:03d}.jsonl.gz")
        if not blob.exists():
            return
        with gzip.GzipFile(fileobj=io.BytesIO(blob.download_as_bytes())) as f:
            for line in f:
                if line.strip():
                    yield json.loads(line)


class _Fields:
    """The screen's sink: field actions by field, and whether the record now being screened had one."""

    def __init__(self):
        self.by_field, self.touched = {}, False

    def __call__(self, trace: dict) -> None:
        if trace["action"] in (REPAIRED, WITHHELD):
            self.touched = True
            into = self.by_field.setdefault(trace["field"], {})
            into[trace["action"]] = into.get(trace["action"], 0) + 1


def replay(reader, today: date, guard, gate=lambda: None) -> dict:
    """What enforce mode would do to every record of one store: the source's report (without its name)."""
    started = time.monotonic()
    fields = _Fields()
    screen = Screen(today, scope="shard", sink=fields)
    manifest = reader.manifest()
    tombstones = changed = 0
    if manifest is not None:
        for n in range(SHARDS):
            if n % 32 == 0:
                gate()  # the owner's control state, checked as the work goes on
            screen.new_shard()  # repeats are found within a shard, as in the runner's diff step
            for record in reader.records(n):
                if is_tombstone(record):
                    tombstones += 1
                    continue
                fields.touched = False
                if screen.record(screen.fields(record)) is not None and fields.touched:
                    changed += 1
    s = screen.summary()
    held = (s["checked"] >= guard.minimum and s["anomalousPct"] > guard.max_anomalous_pct)
    return {"stored": manifest is not None, "manifestRecords": (manifest or {}).get("records"),
            "records": s["checked"], "tombstones": tombstones,
            "anomalousRecords": s["anomalousRecords"], "anomalousPct": s["anomalousPct"],
            "publishedWithFieldsChanged": changed,
            "wouldHold": held, "maxAnomalousPct": guard.max_anomalous_pct, "minimum": guard.minimum,
            "kinds": {kind: {"actions": actions, "reason": REASONS.get(kind, kind),
                             "examples": screen.examples.get(kind, [])}
                      for kind, actions in sorted(s["actions"].items())},
            "fields": {k: fields.by_field[k] for k in sorted(fields.by_field)},
            "withheldFields": dict(sorted(s["withheldFields"].items())),
            "passed": dict(sorted(s["passed"].items())),
            "seconds": round(time.monotonic() - started, 1)}


def assign(stores: list, sizes: dict, tasks: int) -> list:
    """Each task's stores: the largest first, each to the least-loaded task (the same answer in every task)."""
    loads = [[0, i, []] for i in range(max(1, tasks))]
    for s in sorted(stores, key=lambda s: (-(sizes.get(s["store"]) or 0), s["store"])):
        least = min(loads, key=lambda t: (t[0], t[1]))
        least[0] += sizes.get(s["store"]) or 0
        least[2].append(s)
    return [t[2] for t in loads]


def _event(source: str, report: dict) -> dict:
    return {"event": "impact", "source": source, "records": report["records"], "tombstones": report["tombstones"],
            "anomalousRecords": report["anomalousRecords"], "anomalousPct": report["anomalousPct"],
            "publishedWithFieldsChanged": report["publishedWithFieldsChanged"], "wouldHold": report["wouldHold"],
            "kinds": {k: sum(v["actions"].values()) for k, v in report["kinds"].items()},
            "withheldFields": report["withheldFields"]}


def summary(reports: list, skipped: list, at: str, execution: str, mode: str) -> dict:
    """Every source's counts (examples cut to SUMMARY_EXAMPLES per kind) and the whole directory's total."""
    total = {"records": 0, "tombstones": 0, "anomalousRecords": 0, "publishedWithFieldsChanged": 0}
    kinds, withheld, fields, passed, held = {}, Counter(), {}, Counter(), []
    sources = {}
    for r in sorted(reports, key=lambda r: r["source"]):
        for key in total:
            total[key] += r[key]
        for kind, k in r["kinds"].items():
            into = kinds.setdefault(kind, {"actions": {}, "reason": k["reason"], "sources": 0})
            into["sources"] += 1
            for action, n in k["actions"].items():
                into["actions"][action] = into["actions"].get(action, 0) + n
        withheld.update(r["withheldFields"])
        passed.update(r["passed"])
        for field, actions in r["fields"].items():
            into = fields.setdefault(field, {})
            for action, n in actions.items():
                into[action] = into.get(action, 0) + n
        if r["wouldHold"]:
            held.append(r["source"])
        sources[r["source"]] = {
            **{k: r[k] for k in ("label", "store", "stored", "records", "tombstones", "anomalousRecords", "anomalousPct",
                                 "publishedWithFieldsChanged", "wouldHold", "withheldFields", "passed", "fields")},
            "kinds": {kind: {"actions": k["actions"], "reason": k["reason"], "examples": k["examples"][:SUMMARY_EXAMPLES]}
                      for kind, k in r["kinds"].items()}}
    records = total["records"]
    total.update(anomalousPct=round(100.0 * total["anomalousRecords"] / records, 3) if records else 0.0,
                 sources=len(reports), wouldHold=held, kinds=dict(sorted(kinds.items())),
                 withheldFields=dict(sorted(withheld.items())), passed=dict(sorted(passed.items())),
                 fields=dict(sorted(fields.items())))
    return {"at": at, "execution": execution, "modeNow": mode, "rules": "lc_ingest.repair Screen, enforce, scope shard",
            "maxAnomalousPct": reports[0]["maxAnomalousPct"] if reports else None,
            "total": total, "sources": sources, "skipped": skipped}


class Reports:
    """The impact bucket, under one day: the only place the job writes."""

    def __init__(self, bucket, day: str):
        self._bucket, self.day = bucket, day

    def _blob(self, name: str):
        return self._bucket.blob(f"{self.day}/{name}")

    def write_json(self, name: str, data) -> None:
        self._blob(name).upload_from_string(json.dumps(data, indent=2, sort_keys=True), content_type="application/json")

    def read_json(self, name: str):
        blob = self._blob(name)
        return json.loads(blob.download_as_bytes()) if blob.exists() else None

    def create_once(self, name: str, data) -> bool:
        """Write ``name`` only if it doesn't exist; False if another task got there first."""
        from google.api_core.exceptions import PreconditionFailed

        try:
            self._blob(name).upload_from_string(json.dumps(data, sort_keys=True), content_type="application/json",
                                                if_generation_match=0)
            return True
        except PreconditionFailed:
            return False


def run(*, data_bucket, reports, registry: list, guard, today: date, task: int, tasks: int, execution: str,
        gate=lambda: None, log=log) -> dict:
    """This task's part of the replay, then the summary if every source's report of ``execution`` is written.
    Returns {"sources": [...], "summary": bool}."""
    gate()
    stores, skipped = entity_stores(registry)
    readers = {s["store"]: StoreReader(data_bucket, s["store"]) for s in stores}
    sizes = {}
    for s in stores:
        manifest = readers[s["store"]].manifest()
        sizes[s["store"]] = (manifest or {}).get("records") or 0
    mine = assign(stores, sizes, tasks)[task] if task < tasks else []
    at = today.isoformat()
    for s in mine:
        gate()
        report = {"source": s["source"], "label": s["label"], "store": s["store"], "at": at, "execution": execution,
                  **replay(readers[s["store"]], today, guard, gate)}
        reports.write_json(f"sources/{s['source']}.json", report)
        log(_event(s["source"], report))
    written = [reports.read_json(f"sources/{s['source']}.json") for s in stores]
    complete = all(r is not None and r.get("execution") == execution for r in written)
    done = False
    if complete and reports.create_once(f"done-{execution}.json", {"execution": execution, "task": task}):
        result = summary(written, skipped, at, execution, guard.anomalies_in_production)
        reports.write_json("summary.json", result)
        t = result["total"]
        log({"event": "impact-done", "at": at, "sources": t["sources"], "records": t["records"],
             "anomalousRecords": t["anomalousRecords"], "anomalousPct": t["anomalousPct"],
             "publishedWithFieldsChanged": t["publishedWithFieldsChanged"], "wouldHold": t["wouldHold"],
             "skipped": len(skipped)})
        done = True
    elif not complete:
        log({"event": "impact-task-done", "task": task, "sources": [s["source"] for s in mine],
             "waiting": sum(1 for r in written if r is None or r.get("execution") != execution)})
    return {"sources": [s["source"] for s in mine], "summary": done}


def main() -> int:
    from google.cloud import storage

    from lc_core import guard as guard_settings
    from lc_core.control import SystemHalted, require_running
    from lc_core.decisions import Recorder, failure, log_bucket_name
    from lc_core.sources import pipelines

    client = storage.Client()
    data = os.environ["LC_DATA_BUCKET"]
    execution = os.environ.get("CLOUD_RUN_EXECUTION") or "local"
    record = Recorder(COMPONENT, log)
    today = date.today()
    try:
        run(data_bucket=client.bucket(data), reports=Reports(client.bucket(os.environ["LC_IMPACT_BUCKET"]), today.isoformat()),
            registry=pipelines(), guard=guard_settings.load(), today=today,
            task=int(os.environ.get("CLOUD_RUN_TASK_INDEX", "0")), tasks=int(os.environ.get("CLOUD_RUN_TASK_COUNT", "1")),
            execution=execution, gate=lambda: require_running(COMPONENT), log=record)
    except SystemHalted as exc:
        record({"event": "halted", "reason": str(exc)})
        return 0
    except Exception as exc:
        record(failure(exc))
        raise
    finally:
        record.write(client.bucket(log_bucket_name(data)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
