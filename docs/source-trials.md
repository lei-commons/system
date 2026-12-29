# Source trials: a new source is tested once, before production

Owner decisions 2026-11-22:
- "Verify and test all the data sources, quality of data, etc within the test mode before processing them into
  production database. Some of the data sources may not work well."
- "Once the source is tested and promoted to production, no need for those sources to be tested again under
  trial mode. Trial mode should be used only when introducing new data sources or an existing data source has
  completely changed." Trial mode must run the latest code, as production does, and must not use any ongoing
  cloud resources when unused.
- "Once the trial is done, left over data/resources should be cleaned up within 24 hrs … maximum 48 hrs."

## When a trial is used

- **For a new source only.** Its pipeline in `config/sources.yaml` says `stage: trial`. Every other pipeline
  says `stage: production`, and a production source is never measured or re-tested again.
- **For an existing source that has changed completely,** for example a new file format, a new publisher or a
  different register behind the same name. Here a second pipeline (its own job, for example `ingest-xx-v2`)
  goes on trial next to the production one, which keeps serving. The promotion pull request then replaces the
  old pipeline with the new one. A production source is never switched back to `trial`, because that would
  take its records out of the next snapshot.

## What a trial does

- **It only measures.** The trial job downloads the source's file through the gateway, checks it, maps every
  row with the real profile, and measures what it mapped (`lc_ingest.quality`). It keeps no records, no
  changes and no copy of the file: only a small report in `trials/<source>/` in the data bucket. So nothing of
  a trial can reach the snapshot, the database, the site, the releases or DeDi.
- **It runs production's code.** A trial job is deployed by the same workflow, from the same image and commit,
  as the production jobs (`deploy-ingest-bulk.yml`, `LC_CODE_VERSION`). On promotion, the very same job starts
  writing the source's store.
- **It runs only when there's something new to measure.** It runs once when it's first deployed, and then in
  the daily cycle's last step (`trials`), after the snapshot, the load and the DeDi check. There it measures a
  publication only if it hasn't measured that publication with this commit yet. An unchanged day is a
  seconds-long check. A failing trial is logged as `trial-failed` and never fails the cycle.
- **A few run at a time** (owner, 2026-12-28): `trials.parallel` in `config/cycle.yaml`, three today, so one slow
  trial doesn't hold up the others. Each reads its own publisher's host, and the gateway still paces every host.
- **Every run's start and end are in the decision log** (owner, 2026-12-28): "started the trial of", written as it
  starts, and "finished the trial of", with the records measured and the time taken, or why it ended without
  measuring. A start without an end means the run is still going, or was stopped by its time limit.
- **It uses nothing when unused, and leaves nothing once done** (`lc_ingest.trials`).
  - With no source on trial, the cycle has no `trials` step, and a Cloud Run job that isn't running costs
    nothing.
  - **Promoted:** the job's first production run deletes everything under `trials/<source>/`, every version,
    before it does anything else. The daily cycle runs it within 24 hours of the promotion.
  - **Dropped from the registry:** when the pull request merges, `deploy-ingest-bulk.yml` runs the job once
    with `LC_CLEANUP=1`, which deletes `trials/<source>/` in every version, and then deletes the job. This
    takes minutes. Only jobs whose last deploy labelled them a trial are removed this way.
  - **Safety net:** the data bucket's lifecycle deletes `trials/` objects older than 2 days, and replaced
    versions after 1 day. A live trial rewrites its reports on every daily run (`trial-refreshed`), so the net
    never takes a live trial's report. It only catches leftovers the two paths above missed, for example when
    the system was paused and deploys didn't run.
- **It screens every record, as production does** (see "Anomalies" below).
- **It reports.** The `quality` event, which the private status report (`status.yml` in `lei-commons/status`)
  prints, carries counts, register vocabulary and a few examples:
  - records, and why rows were skipped;
  - how full each field and address part is;
  - the status words, and how many records have a word `config/status.yaml` doesn't map;
  - legal forms and countries;
  - the shapes of registration numbers, and, if the source declares number schemes, how many numbers match each;
  - for each anomaly kind: how many records showed it, what the screen did, and up to 3 examples. An example
    gives the directory ID, the register number, the field and the rule. It includes the offending value only
    for a date or a name shape, cut to 60 characters. It never includes a contact-like value or an address;
  - the anomalous records and their share, and the withheld fields.

  The report in `trials/<source>/` holds the same, plus a sample of 25 records and each kind's first day
  (`anomalyFirstSeen`). The admin **Trials** tab shows the report, the checklist below, the anomaly ledger's
  summary and the last failure. The sample stays in the bucket; the daily check-in's report carries the counts
  and examples only.
- **It checks the file's layout.** New profiles name the columns they need. A file without them stops the run
  with the missing and present column names, never values. A layout read about in documentation, but never
  seen (the session never downloads), is confirmed or corrected on the first run.

## A trial that keeps failing is marked invalid

Owner decision 2026-11-22: "After few trials/tries across few days (say 3 days), if it is established that a
particular data source is invalid, then it must be marked so and not to be processed anymore. In the Data sources
tab, it can be shown as "invalid" with reason given against that data source. ... Allow admin to explicitly
re-approve such invalid ones. If so, it should be tried again over few days (say 3 days) and then if it is still
erroring out, mark again as "Invalid" with date and reason against that data source." (`lc_core.validity`)
Owner decision 2026-12-25: "issues caused by our own code must not eat into a trial's days."

- **Counting.** The trial job keeps `trials/<source>/validity.json`. A run that fails (an error, or one that ends
  denied or held without measuring) records its UTC day in `failedDays` as `{day, class, reason}`; retries on the
  same day are one entry. A run that measures, or finds nothing new to measure, empties the list. Runs that stop
  because the system is paused, the job is busy, the source is held or announced down, or the source isn't
  approved say nothing about the source and record nothing. A file from before the classes existed holds plain
  days; they are read as `unknown`.
- **Whose fault.** Owner decision 2026-12-25: "issues caused by our own code must not eat into a trial's days."
  Each failed day gets a class from the issue register's rules (`config/issues.yaml`, `lc_core.issues`; the same
  rules the check-in classes the day's issue by):
  - `ours`: our own code or our own gateway's policy: an exception such as `KeyError`, `ValueError` (a profile's
    missing column, a schema mismatch), `AssertionError` or a parse error, and the gateway refusing our own request
    (`bad-url`, `sftp-not-served`, a host or path outside our configuration);
  - `outside`: the source answered with an error or couldn't be reached: 5xx, a connection error, an upstream
    timeout, the gateway's `upstream-error`;
  - `owner`: a refusal (401, 403, 451, `robots-disallowed`) or a missing or refused credential;
  - `unknown`: no named rule matches (only the register's catch-all does).

  Only `outside`, `owner` and `unknown` days count; `unknown` counts, conservatively, so a fault nobody has named
  is never assumed to be ours. A day counts if any of its failures counts. A day of `ours` is kept, shown on the
  Trials and Data sources tabs as "not counted", and logged as `trial-day-not-counted` (class and error type
  only). A trial failing only through our own faults is therefore never marked invalid; the check-in tracks the
  fault as an `ours` issue in the issue register (`docs/issues.md`), which emails the owner once it has lasted
  `alert.ours_after_days`, so it is never silently ignored.
- **Restarting after a fix.** A fault of ours can look like the source's (Florida's SFTP timeouts of 2026-12-24
  and 2026-12-25 came from our gateway, but arrived as `upstream-error`, class `outside`). The pull request that
  fixes it sets, or bumps, the source's `trial_restart: {date, pr, why}` in `config/sources.yaml` (the fix's day,
  its number as `#<n>`, the fix in a few words). The trial's next run sees a value it hasn't stored, drops every
  failed day recorded so far, stores the new value and logs `trial-count-restarted` with the old count. The same
  value never restarts the count twice. A restart never lifts an invalid mark: only the owner's re-approval does.
  The registry is a sensitive path (`config/approvals.yaml`), so a restart needs the owner's approval like any
  other change there.
- **Marking.** On the day the counted days reach `trials.invalid_after_failed_days` in `config/sources.yaml` (3),
  the source is marked invalid with the date and the reason: the counted days, the days of ours that weren't
  counted, and the last error with its message. The public log gets `trial-invalidated` with the count, the class
  and the error's type only.
- **Stopping.** From then on the job stops as soon as it starts (`trial-invalid`): it fetches nothing and measures
  nothing. It still rewrites `validity.json`, so the trial lifecycle rule never takes the mark. The Data sources
  tab shows the source as **Invalid**, with the date and reason, and the Trials tab says the same.
- **Re-approving.** The owner can re-approve it on the Data sources tab ("Re-approve for a new trial", a reason and
  a fresh authenticator code). That writes an approval newer than the mark, and the server refuses it unless the
  source really is marked invalid. At its next run the job moves the mark into the history (`trial-retried`) and
  starts counting from zero, so the source gets the full number of days again. If it still fails, it is marked
  invalid again, with the new date and reason; the tab lists the earlier marks.
- **Writes.** The job writes the mark in the data bucket. Only the owner's actions write approvals, in the control
  bucket, so a job can never approve itself.
- **Scope.** Only sources on trial are marked. A production source that fails keeps its records and is reported by
  `source-failed` and its health, and the owner decides what to do with it.

## Promotion: once

A source moves to production through one pull request that changes its `stage` to `production`. Owner decision
2026-11-22: "Once a new data source has gone through trial and tested for data access and data structure etc., no
need to ask for approval to promote it to production for each data source. Sensitive code/system changes should
be explicitly approved through admin console." So a promotion needs no approval: the owner-approval workflow
passes it on its own (`lc_core.approval_rules.promotion_only`) when it does nothing else, that is:

- it changes only `config/sources.yaml`, the rendered `infra/workflows/daily-cycle.yaml`, and tests or docs;
- the registry is unchanged except for pipelines whose `stage` goes from `trial` to `production`;
- the cycle is unchanged except for the promoted jobs leaving the trials step (and joining the ingest list,
  which `deploy-cycle` checks against `render_cycle.py` before deploying).

Anything more in the same pull request (a profile fix, a new host, another registry field) needs the owner's
approval as before, so fixes go in their own pull request first. The session merges a promotion once CI is green,
and only when the trial's numbers pass this checklist, which the pull request quotes:

1. at least one complete run has finished (a `quality` event), and the files' columns matched, with enough
   records measured (at least `min_records`, config/cycle.yaml `checkin.trials`, 100 to start);
2. the record count is plausible for the register, and skips are explained (people dropped, linked records);
3. the fields the register is known for are filled, and the sample reads correctly;
4. every status word is mapped (`statusUnmapped` is 0), so the status filter and dashboards are right;
5. every anomaly kind has had its fix window: `fix_window_days` (3) cycle days from the day the kind first
   appeared, for the fixer to trace it and try every fix it can, at both the field level and the record level;
   and at most `max_anomalous_pct` (30%) of the records are anomalous (see "Anomalies");
6. the registration numbers have one main shape (95% or more), or, for a register whose numbers legitimately
   come in more than one shape, 95% or more of them match one of the schemes it declares. A shape writes digits
   as 9 and letters (of any alphabet) as A. A source declares its schemes in `config/sources.yaml`, in its
   `pipeline:` entry, as `number_schemes: {name: pattern}`. Each pattern is a regular expression that must match
   the whole number, and the registry refuses to load with a pattern that doesn't compile. The comment beside the
   entry says why the source needs them. For example, Colombia's number is either the NIT or
   `<chamber>-<matrícula>`, and Germany's starts with the court's name. The trial then reports `numberSchemes`
   (the count per scheme, the first one a number matches, plus `(none)` for the numbers matching none) and
   `schemeShare` (the share matching any). The check keeps its purpose: a mapper reading the wrong column as the
   number still fails, because those values match no declared scheme. Declaring schemes changes `config/**`, so
   it is its own pull request with the owner's approval, never part of a promotion.

Items 1, 4, 5 and 6 are checked automatically by one rule (`lc_core.trial_checks`), which both the daily check-in
and the Trials tab use. The fixer judges items 2 and 3 from the check-in's report. Each measured trial's row there
carries its fill rates (fields and address parts), status words, legal forms, number shapes (and declared schemes)
and skip reasons. For
each anomaly kind it also carries the count, share, reason, action, first day, window day and up to 3 examples.
When these read right for the register, the fixer opens the promotion pull request; when they don't, it opens a
mapping fix. The Trials tab's sample of records is still there for the owner.

Before a promotion pull request merges, it must quote, for each anomaly kind, the count, the reason and the
strategies the fixer tried. The fixer's status issue for that kind records those strategies. The session checks
this at merge; no code enforces it.

When promoted, the source publishes all its non-anomalous records. Its anomalous records stay in its anomaly
ledger.

## Anomalies: fix first, then withhold a field, then mark the record (owner, 2026-12-26)

"Any record going into production, anomaly or field accuracy measurement MUST BE strictly enforced… try all possible
strategies during trial to fix the anomalies, both field level and record level. ONLY if, finally, the record
CANNOT be promoted, mark as anomalous record."

Every ingestion run screens every entity record, on trial and in production (`lc_ingest.repair`, called by
`lc_ingest.runner`, which every source's job uses). Each detector does one of four things:

- **passes** the record;
- **repairs a field**;
- **withholds a field**: leaves it blank with its reason. This is the field fix of last resort;
- **marks the record anomalous**: the record is never published.

What each detector does:

- **Dates.** A date written as a date-time or as YYYYMMDD is rewritten as YYYY-MM-DD. A date that can't be read,
  is after the run's day or is before 1600 is withheld. So is a dissolution date that comes before the
  incorporation date.
- **Contact-like values.** An email address or phone number is withheld wherever it appears, so it is never
  published.
- **Long legal names.** A legal name longer than 250 characters has its spaces collapsed. If the source joined
  several names into it, it is split: the first stays the legal name and the others become other names. If
  neither works, it is published as registered (owner, 2026-12-29), counted as `passed: long name as registered`.
  Only a name over 2,500 bytes makes the record anomalous: the directory can't index it.
- **Unusual legal names.** A name made of digits ("6017991") or holding a web address is the registered name. It is
  published as registered (owner, 2026-12-29 and 2026-12-27) and counted as passed.
- **Unusable legal names.** A legal name that is empty or one character long, has neither letters nor digits
  ("---"), or has undecodable characters makes the record anomalous.
- **Required fields.** A record needs a usable legal name, a directory ID, and a jurisdiction or a country. A
  record missing any of them is anomalous, including one whose name was withheld as contact-like.
- **Repeats.** The first record with a directory ID is kept; a later one is anomalous. A record is also anomalous
  when an earlier record has the same name, country, postcode and register number, or the same name, country and
  postcode where neither has a register number. Two exceptions:
  - the same name, country and postcode with different register numbers is a distinct entity: it passes, counted
    as `passed: distinct numbers`;
  - a record already flagged as a possible duplicate and kept apart under constitution Article 4.2 passes.

  In production, repeats are found within each store shard. A directory ID always lives in one shard, so repeated
  IDs are always found. The same name under two different directory IDs is found only when both land in the same
  shard.

Every trace goes into the source's private **anomaly ledger**, which sits beside its store
(`lc_ingest.anomaly_ledger`), so it has the store's retention and is deleted with a trial's store:

- `<store>/anomalies/latest.jsonl` holds one line per trace from the latest day. Each line gives the publication,
  directory ID, register number, kind, field, action, reason, rule and mode, and the record's first and last day
  with that kind.
  - The offending value appears only for a date or a name shape, cut to 60 characters. It never appears for a
    contact-like value or an address.
  - A source read in several files a day keeps the lines from all of them.
  - The file holds at most 200,000 lines. Any more are only counted.
- `<store>/anomalies/summary.json` holds the day's counts by kind and action, with each kind's reason, first and
  last day, and up to 10 example lines. It also holds the withheld fields, the anomalous share, each run's own
  counts and a 90-day history.

Where the ledger is shown:

- the admin **Trials** tab shows a trial's ledger summary, with each kind's fix-window day;
- the admin **Data sources** page shows a production source's ledger summary;
- the daily check-in's report carries the per-kind counts and examples.

The full ledger stays in the bucket. The admin views don't page through it yet; they show the summary and its
examples.

**Production: newly promoted sources enforce; the older ones are measured first.** A source promoted since
2026-12-29 enforces from its first production run (owner: "all new ones from now onwards"), so it publishes what its
trial would have. Nothing has to be set in the promotion PR: `config/sources.yaml` `volume_guard.measured_sources`
lists the sources that were in production that day, and every other one enforces. The list only shrinks.

For the listed sources, `volume_guard.anomalies_in_production` sets how production runs handle anomalies. It is
`measure` until the owner has studied the impact and re-confirmed (owner, 2026-12-26). In measure mode, a production
run:

- runs every check and field fix;
- publishes its records exactly as before;
- writes its ledger lines with `"mode": "measure"`;
- logs an `anomalies` event with the counts of what it would have done. The check-in labels these "measured, not
  applied";
- never holds a run.

Switching them all to `enforce` is a one-line config change; removing one from `measured_sources` switches that one.
In enforce mode, production publishes only screened records. A record already published that turns anomalous in a
later publication keeps its last good version. Repeats are found within a shard, as described above, so the same
name under two directory IDs can pass in production where the trial found it.
A run whose anomalous share is over `max_anomalous_pct` is then held like a volume-guard hold: the last good data
is kept and the check-in flags it. Runs with fewer than the guard's `minimum` records aren't judged. Trials always
enforce, since their data is never published.

In either mode, an anomaly kind that is new since the source's previous run is flagged in the check-in for the
fixer to trace.

Measure mode only sees the records each day's publications bring. To see what enforce would do to all the data
already in production before switching, the anomaly impact replay screens every production store once, in
isolation, and writes only a report: see [anomaly-impact.md](anomaly-impact.md).

After promotion, the job's next run first deletes the trial's reports, then processes the publication into the
source's store. The next snapshot adds those records as a normal changes day.
