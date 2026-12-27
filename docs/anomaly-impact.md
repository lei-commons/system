# Anomaly impact replay: what enforcing the anomaly rules would do to production data

Before production enforces the anomaly rules (`config/sources.yaml` `volume_guard.anomalies_in_production:
enforce`; [source-trials.md](source-trials.md), "Anomalies"), the owner wants to know what they would do to the
records already in production (owner, 2026-12-26), source by source:

- how many records would lose which field;
- how many would be anomalous, and so not published;
- why, with examples;
- which sources would be held.

Measure mode doesn't answer this. It only screens the records each day's publications bring. The replay answers
it once, for every stored record, and changes nothing.

## What it does

`anomaly-impact` is a Cloud Run job, `python -m lc_ingest.impact`, in the ingest-bulk image. It works through each
production source's entity store: the `store` of every `stage: production` pipeline in `config/sources.yaml`.

- **Skipped.** Relationship stores (`relationships:`, e.g. GLEIF's) have no names or dates, and the runner never
  screens them. Sources on trial keep no production store. The summary lists what it skipped.
- **Reading.** It reads the store's manifest and its 256 record shards, one at a time. It streams each shard
  line by line, so only one shard's compressed bytes are in memory.
- **Screening.** It screens each record exactly as the runner's diff step does in enforce mode: lc_ingest.repair's
  own `Screen(today, scope="shard")`, `new_shard()` for every shard, then `screen.record(screen.fields(record))`.
  The replay imports the rules; it has none of its own.
- **Tombstones.** `merged:` records (lc_core.tombstone) are counted apart. No run screens them.

Within a stored shard every directory ID is already unique, so the "directory ID repeated" kind never shows. The
same-name rule sees records in directory-ID order: the first of two look-alikes is the one kept.

The job's tasks (`config/cycle.yaml` `anomaly_impact.tasks`) share the sources between them, largest store first.
Each task logs one `impact` event per source, with counts only. The task that finds every source's report of the
run written then writes the summary and logs `impact-done`, once. That event also goes into the decision log.

## Isolation

- **Identity.** The job runs as its own service account (`impact`, infra/terraform/iam.tf). It can:
  - read objects in the data bucket;
  - write objects only in its own report bucket;
  - read the owner's control state;
  - add events to the decision log (create only);
  - write its own logs.

  It can't write a store, the database, the snapshots or a release. It isn't a gateway caller.
- **No internet.** It runs on the sealed jobs network (network.tf). There, only Google's private API range is
  reachable, so it talks to Cloud Storage and nothing else.
- **Owner control.** It checks the control state (`job:anomaly-impact`) before each store and as it goes.
  Pausing the system or the job stops it.
- **Code.** The stores are read through `lc_ingest.impact.StoreReader`, which has no method that writes. The tests
  run it against a store that fails on any write.

## Running it

- **First run.** Terraform creates the job, its identity and its bucket when the owner reruns the bootstrap. The
  next ingest-bulk deploy (deploy-ingest-bulk.yml) rolls its image out and starts it once, the first time it finds
  the job has never run.
- **Later runs.** Only the owner starts it again, on the admin page: Run now, "Anomaly impact replay".
- **Reruns.** A rerun on the same day overwrites that day's reports.
- **Cost.** Its compute is about that of one snapshot build: every stored record is read once, by
  `anomaly_impact.tasks` tasks of 1 CPU each.

## Reading the report

The reports are in the private impact bucket, under the day. The bucket's lifecycle deletes them after
`anomaly_impact.report_retain_days`.

**`<day>/sources/<source>.json`**: one source in detail.

- `records`: records screened (tombstones apart, in `tombstones`).
- `anomalousRecords`, `anomalousPct`: records that would not be published.
- `wouldHold`: whether the source's share is over `max_anomalous_pct` (with at least the guard's `minimum`
  records). Enforce mode would then hold its runs and keep the last good data.
- `publishedWithFieldsChanged`: records still published, but with a field repaired or withheld.
- `fields`: each field's repaired and withheld counts. `withheldFields` gives the withheld counts alone.
- `kinds`: each anomaly kind's actions, its reason and up to 10 examples.
- `passed`: records passed on purpose, e.g. `distinct numbers`, the same name with different register numbers.

**`<day>/summary.json`**: the whole picture.

- `total`: the whole directory, including `wouldHold`, the list of sources that would be held.
- `sources`: every source's counts, with up to 3 examples per kind.
- `skipped`: the stores left out.

**Examples.** These follow lc_ingest.repair's value rules. Each shows:

- the directory ID;
- the register number;
- the kind, field, action, reason and rule;
- the offending value, for date and name-shape kinds only, cut to 60 characters.

They never show a contact-like value or an address.

**Admin page.** The owner reads each day's report in full on the admin page's Reports tab (docs/admin.md,
"Reports"; owner, 2026-12-27). Once marked read there, the site removes that day's reports
`reports.remove_after_read_days` later (config/site.yaml, default 7). The site can list, read, write and delete
objects in the impact bucket for this, nothing more.

**Status report.** The private status report prints the summary compactly. The status identity can read the
impact bucket, nothing more there.
