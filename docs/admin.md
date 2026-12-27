# The admin area and its two factors

Owner decision 2026-11-21: every administrative action and system change sits behind two-factor
authentication before the directory opens to the public.

## Where

`https://<domain>/admin/` (the domain is the Terraform variable `site_domain`, never in this repository; the admin
settings are config/site.yaml `admin`). It is the only place for owner actions: the
separate owner console (`owner-console`, its own run.app address) was retired on 2026-11-22. It holds:

- **System**: the cycle, jobs, control state, and every owner action (pause, stop, resume, manual mode,
  run a job, pause or resume one job, the monthly budget), plus two tools: **probe a URL** (the source's first
  kilobyte through the gateway, as the ingest-gleif job; allow-listed hosts only) and the **load test** (a
  synthetic copy of the database, timed and dropped, as the load-db job). They replaced the gateway-probe and
  load-test workflows; their results show in the status report (`status.yml`, in the private `lei-commons/status`);
- **Data sources**: approve, deny or keep pending; add, edit or remove a source; leave Claude a suggestion;
  re-approve a trial marked invalid after failing on several days, for a new trial (docs/source-trials.md);
- **Approvals**: pull requests that change sensitive paths (`config/approvals.yaml`: how the system is built,
  deployed and given access, and how the owner signs in) wait here. The owner approves a pull request's exact
  head commit with a reason and a fresh code; the site then sets its `owner-approval` status to success as the
  `lei-commons-guardian` GitHub App. The owner-approval workflow (`pull_request_target`, so always main's own
  copy and rules) sets the status for every pull request: success at once when nothing sensitive changes,
  otherwise pending, assigned to the owner, with a comment linking here. Branch protection on `system`'s main
  requires it, with `tests`, `lint` and `conduct-policy`, for admins too (set 2026-11-22). The private
  repositories that take pull requests (releases, intake, the ledgers) call the same workflow and rules
  (`private-repos/owner-approval.yml`, installed by `private-repos/install.sh`); GitHub's free plan can't protect
  their branches, so there the session never merges a sensitive change without it;
- **Log**: the decision log, a day at a time, with the day's summary first (owner, 2026-11-22; see below);
- **Reports**: reports the system writes for the owner, read here rather than outside the system (owner,
  2026-12-27; see below). For now the anomaly impact replay's (docs/anomaly-impact.md);
- **Second factor**: set up the authenticator, or rotate its key.

The rest of the site (Search, Graph explorer, Dashboards, Data) stays at `/`. It is still private behind IAP;
going public later removes IAP there and never touches the admin area.

**Navigation** (owner, 2026-12-27). The header has one **Admin** tab, shown only to an admin (the page asks
`/api/v1/me`; hiding it is a courtesy, since the server checks every request). Inside `/admin/` the sections are
listed beside the page (`static/admin-nav.js`), grouped by what they do: **Review** (Approvals, Reports, Trials,
Issues), **Operate** (System: the cycle, jobs, actions and budget; Data sources), **Audit** (Log) and **Security**
(Second factor). On a phone the list becomes a menu above the page. Each section keeps its own address
(`/admin/#/approvals`, `/admin/#/reports`, `/admin/#/log/<day>`, ...), so links in emails, the check-in and pull
request comments still land on it; an old link to a section at `/` moves to `/admin/`, and `#/admin` opens the
area. Approvals waiting and unread reports show as counts on their sections and, in total, on the Admin tab
(inside `/admin/` only: the admin APIs answer only there).

## Everything is logged

Owner decision 2026-11-22: every system event, admin action and change is summarised and logged, not only the
data jobs. All of it goes into the same hash-chained decision log (`lc_core.decisions.write_events`), sealed
each morning with the jobs' decisions and anchored in Rekor with the snapshot:

| What | Recorded by | Actor |
| --- | --- | --- |
| The jobs' decisions (downloads, loads, snapshots, DeDi) | each job (`lc_core.decisions.Recorder`) | `job:<name>` |
| Every admin action and refused code: state, budget, runs, tools, sources, second factor, approvals | the site's admin area | `owner` |
| Every merge into `system`'s main | `.github/workflows/changes.yml` (`scripts/record_change.py`) | `github:system` |
| Every deploy, when it finishes (done, failed or stopped) | `.github/workflows/changes.yml` | `github:deploy-<name>` |
| Every Terraform apply (counts and resource types) | `bootstrap/bootstrap.sh` | `owner` |
| The budget guard's pause | the budget guard | `service:budget-guard` |
| A report removed after it was read (Reports) | the site | `service:site` |

The owner shows as `owner`, never their email, because the log becomes public with the rest of the system.
Before 2026-11-22 admin actions and the guard's pauses were kept beside the chain (`owner-control/`,
`budget-guard/`); the Log page still shows them on their day, marked "not chained". Recording never stops the
change it records: a failure to write is itself logged (`decision-unrecorded`) or warned in the workflow.

## The two layers

1. **IAP with re-authentication.** The load balancer sends `/admin`, `/admin/*` and `/api/v1/admin/*` to their
   own backend service (`lc-site-admin`, infra/terraform/site_lb.tf). IAP there admits only the owner's
   Google account and asks them to sign in again with 2-step verification (`admin.reauth_method`) whenever
   the last sign-in is older than `admin.reauth_max_age_minutes`. The site accepts admin requests only with
   that backend's IAP token (`LC_IAP_ADMIN_AUDIENCE`), so the admin paths can't be reached through the
   ordinary backend. Until the owner's bootstrap creates the admin backend, the variable is unset and the
   site logs `admin-without-reauth` at startup.
2. **A fresh authenticator code for every change.** Each action and each second-factor step needs a code from
   the owner's authenticator app (RFC 6238, `lc_core.totp`). A code works once across every service; five
   wrong codes lock all services out for five minutes (the count is kept in the control bucket, so a restart
   doesn't reset it). Every action, and every refused code, is recorded in the decision log (never the code).
   One step takes no code (owner, 2026-12-27): marking a report read on the Reports page. It changes nothing but
   when the report is removed; IAP's re-authentication still guards it, and it is recorded like every action.

## Reports

`lc_site.reports`; owner, 2026-12-27: "Make anomaly report available under admin/reports tab rather than an
external claude report. Once admin marks that as read (no need for 2-fa for that action), it can be removed after
"n" days (default to 7)."

- **What it lists.** Every report, newest first, read or unread, with its headline figures. A report kind is a
  private bucket of its own with one report per day under `<day>/` (`lc_site.reports.KINDS`). The only kind so far
  is the anomaly impact replay: a day with a `summary.json` in the impact bucket.
- **One report.** `#/reports/anomaly-impact?id=<day>` shows it in full: the totals (records, anomalous records
  and their share, records published with a field withheld or repaired, sources over the limit), the kinds (kind,
  actions, count, top sources), the withheld fields, and every source as an expandable row with its kinds and
  example traces (up to 10 per kind, from the source's own report). Examples show only the directory ID, the
  register number, the kind, field, action, reason and rule, and an offending value only for date and name-shape
  kinds, as the job wrote it. Never a contact-like value or an address.
- **Mark as read.** `POST /api/v1/admin/reports/read` `{"kind", "id"}`, same-origin JSON, no code. It writes
  `<day>/read.json` (`readAt`, `by: owner`, and the report's run, so a rerun the same day is unread again) and
  records `report-read:<kind>/<day>` in the decision log.
- **Removal.** A report read more than `reports.remove_after_read_days` ago (config/site.yaml, default 7) is
  removed when the Reports list is next asked for (checked at most once an hour): every object under its day is
  deleted, and `report-removed:<kind>/<day>` recorded. An unread report is never removed this way; the bucket's
  own lifecycle (`anomaly_impact.report_retain_days`) still deletes every report in the end.
- **Access.** The site may list, read, write and delete objects in the impact bucket (`objectUser` on that bucket
  alone, infra/terraform/iam.tf), applied by the owner's bootstrap rerun. Until then the page shows the kind as
  unreadable.
- **A new kind.** A `DayReports` subclass in `lc_site.reports`, its bucket and the site's access to it in
  Terraform, and its detail view in `static/views/reports.js`.

## The key

Kept in Secret Manager (`console-totp`), in one of three states (`lc_core.second_factor`): being set up
(shown on the Second factor page until a code from it activates it), active, or rotating (the current key
still works until a code from the new one replaces it). Starting a rotation needs a code from the current
key, and once a key is set up no page load ever shows a key, so reaching the admin area is never enough to
change it.

Break glass: the owner, with their own Google account, can add a new version of the secret in the Cloud
console (for example `pending:<new base32 key>` to start over), then set it up on the Second factor page.

## A source's credential

Some sources need a login or key that the publisher gives out, such as Florida's SFTP login, published on its download page. Such a source declares it in `config/sources.yaml` as `credential: {kind: sftp-login | api-key, fields: [...]}`. Its card on Data sources then shows the credential's state and a **Set credential** button (**Replace credential** once one is set), which asks for the fields and a fresh code (owner decision 2026-12-24; Article 2.2).

- **Where the values go:** Secret Manager only, as a new version of `source-credential-<id>` (created by the bootstrap; `infra/terraform/credentials.tf`). They never go to a repository, the control bucket, the decision log or the site's log.
- **What the page shows:** never the values again. It shows whether a credential is set, since when and which version, plus the last login's result, which the job writes beside its store as `credential.json`: ok, refused, or missing (waiting).
- **What the decision log records:** who set it, when, the source, the fields' names and the secret version.
- **Who may use it:** the site may add versions and read metadata; only the conduct gateway may read a value. Jobs never hold one.
- **Before it is set:** the source's runs wait (`waiting-for-credential`), and no failed trial day is counted.
- **When the source refuses it three times:** the owner gets an email, "a source refused its SFTP login", with the source and host. Check the source's site and replace the credential here.

## Changing the settings

Edit `admin` in config/site.yaml (method, maximum age, paths) through a pull request; the owner's bootstrap
rerun applies it. Add paths to the app (`lc_site.server.is_admin`) in the same change; a test checks they
agree.
