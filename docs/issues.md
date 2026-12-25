# The issue register

Owner, 2026-12-25: "you need to have a monitoring mechanism to track errors, log them for action in terms of any
software/system fixes, and auto-fix them as part of daily cycles", and errors brought "out to admin for any manual
intervention". The system tracks its own persistent problems; nobody has to find them in the logs.

## What becomes an issue

The final check-in (services/checkin, `--stage final`) observes the day: each production source, each trial (and
its status words), the snapshot's unmapped status words, the web-claims pilot, the cycle's steps, DeDi, the
check-in itself, the scheduled GitHub workflows and Cloud NAT. Each observation is ok or failing.

Only **persistent** problems fail: something still failing after all of the day's tries and any recovery run. A
failure that came right within the day (a later try worked) is never an issue; the daily email counts it under
"recovered on its own". A GitHub release or ledger sync that failed so far isn't one either (GitHub tries again).

A failing observation opens an issue, or refreshes the open one; an ok observation closes every open issue of that
part ("works again"). A part not observed at all for `stale_after_days` (a source that left the registry) has its
issues closed. Closed issues are kept `closed_kept_days`.

## Classes (config/issues.yaml)

The first rule whose `when` matches the failure decides its class and its next step (`action`):

| Class | Meaning | What happens |
|---|---|---|
| outside | The source is down or unreachable (5xx, no connection, a timeout reaching it, HTTP 429) | The source is **held** (below). The day is ATTENTION, not FAILED. |
| ours | A fault on our side: code, config, a model ID | The fix queue. Emailed once it has lasted `alert.ours_after_days`. |
| owner | Needs the owner: a credential, a re-approval, a refusal (401, 403, 451) to take up with the source | Emailed the day it opens; the admin page's Issues tab shows the step. A refusing source is held too, so we stop asking it. |

The same rules class a trial's failed days (`lc_core.validity`; owner, 2026-12-25: "issues caused by our own code
must not eat into a trial's days"). There only a named rule decides: a failure that only the catch-all matches is
`unknown`, and counts towards the invalid mark, while a day of `ours` never does. The rules named as ours (our
code's own exceptions, our gateway refusing our own request) come just before the catch-all
(`docs/source-trials.md`).

## Automatic holds

A source (on the `ingest-bulk` image) that failed with a hold rule on every try of a day is held from the next
cycle: its job still runs once a day, and if it fails the same way it logs `source-unavailable` (`auto: true`)
and ends cleanly, so the cycle doesn't retry it and a trial doesn't count a failed day. The first day it works,
the check-in lifts the hold and closes the issue. A hold `holds.escalate_after_days` old becomes the owner's
(the source may have moved, closed or changed its terms). An outage announced in config/sources.yaml
(`unavailable: {until, why}`) still wins: the job doesn't ask the host at all.

## Where it lives (stable layout)

In the control bucket, written only by the check-in's identity (infra/terraform/checkin.tf), read by the jobs, the
site and, later, a read-only identity that mirrors issues to a private GitHub repository:

- `issues.json`: the register, the index. `{version, day, updated, issues: {<key>: issue}, holds: {<source>: hold}}`.
  - An issue: `key`, `scope` (the part: `<component>:<subject>`), `component`, `subject`, `label`, `class`,
    `state` (`open`, `auto-handling`, `waiting-on-owner`, `closed`), `action`, `firstSeen`, `lastSeen`,
    `daysSeen`, `detail` (counts and states), `job`, `held` (the hold's start), `alerted` (the day it was emailed),
    `evidence` (the newest bundle's name), and once closed `closed` and `closedWhy`.
  - A hold: `since`, `key` (the issue that holds it), `job`, `why`.
- `issues/<key>/<day>.json`: each issue open that day, its evidence:
  `{version, day, issue: {...the issue's fields}, events: [...], exception: {type, message, run, ts}, exceptions, frames: [...]}`.
  - `events`: the job's structured events of the day (the check-in's kept fields, plus our own message).
  - `exception`: the last exception's type and our message; `frames`: the traceback's tail as `file:line in function`.

A key is a part and a kind of failure, never a message: `source:au-asic:FetchError-503`,
`trial:us-fl-dos:waiting-for-credential`, `web-claims:pilot:model-errors`, `quality:nz-charities:statusUnmapped`.

## Never in it

Records, page text, personal data or secrets. Messages are scrubbed (services/checkin/checkin/evidence.py): a URL
keeps its scheme, host and path, not its query; quoted values, email addresses and long digit runs are replaced;
tracebacks keep their frames, not source lines or locals. The status report (status.yml, in the private `lei-commons/status`) gets only counts, classes,
states, keys and the configured next steps (`issue-register`, `issue-opened`, `issue-closed`, `source-held`,
`hold-lifted`, `issue-escalated`, `issues-need-owner`); openings, closings and holds are in the decision log.

## Emails

The daily check-in email's "other" line counts the open issues by class, and its "needs" line lists the issues
emailed today. Issues for the owner (class owner, or ours lasting) also go out the same day in one separate email,
"N issue(s) need action" (event `issues-need-owner`), at most once per issue.
