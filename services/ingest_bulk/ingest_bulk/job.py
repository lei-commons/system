"""Ingestion for national registers published as bulk files (lc_ingest.bulk): one image, one job per register.

The job's LC_SOURCE names its register (ie-cro, ...). Each run processes the register's file once per
ISO week, through the conduct gateway, and only after the system is running and the owner has approved
that source.

A source on trial (config/sources.yaml stage; docs/source-trials.md) runs this same image, deployed by the
same workflow, so it always runs production's code. It only measures: it keeps no records, only its quality
report, in trials/<source>/, and measures a publication again only when the code changes (LC_CODE_VERSION,
the deployed commit) or a new publication appears. Its reports go when the trial ends (lc_ingest.trials):
on promotion, at the start of the first production run; dropped from the registry, by LC_CLEANUP=1.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import date

from lc_core.allowlist import AllowList
from lc_core.approvals import require_approved
from lc_core.control import SystemHalted, require_running
from lc_core.decisions import Recorder, failure, log_bucket_name
from lc_core.fetch import Gateway
from lc_core.lease import Busy, lease
from lc_ingest import health
from lc_ingest.runner import run_ingest
from lc_ingest.bulk import Profile
from lc_ingest.profiles import PROFILES
from lc_ingest.store import GcsStore


def log(record):
    print(json.dumps(record, sort_keys=True), flush=True)


def profile_for(source: str) -> Profile:
    if source not in PROFILES:
        raise SystemExit(f"LC_SOURCE must be one of {sorted(PROFILES)}, not {source!r}")
    return PROFILES[source]


def gate_for(profile: Profile):
    def gate():
        """Run only while the system is running and the owner has approved this source."""
        require_running(f"job:{profile.job}")
        require_approved(profile.source)
    return gate


TRIALS = "trials"  # the data bucket's prefix for trial reports (lc_ingest.trials)


def code_version() -> str:
    """The deployed commit (deploy-ingest-bulk.yml sets LC_CODE_VERSION), short: a trial re-measures when it changes."""
    return (os.environ.get("LC_CODE_VERSION") or "local")[:12]


def find_for(profile: Profile, today: date, part=None, code: str = None):
    inner = _find_for(profile, today, part)
    if not code:
        return inner

    def find(gateway, manifest=None):  # a trial: the same publication is measured again under new code
        key, url, filename = inner(gateway, manifest)
        return f"{key} @{code}", url, filename
    return find


def _find_for(profile: Profile, today: date, part=None):
    def find(gateway, manifest=None):
        if part:  # one of a register's several files: its own key, so each is processed once a week
            name, url = part
            if callable(url):  # a file that moves: its catalogue is asked now, after the gate
                url = url(gateway)
            key = f"{profile.key(today)} {name}"
            return key, url, f"{profile.filename}-{profile.key(today)}-{name}{profile.extension}"
        if profile.plan:  # an API read in slices: the next slice, from the cursor in the store's manifest
            key, url = profile.plan(gateway, manifest if manifest is not None else {}, today)
        elif profile.locate:  # the register's file moves with each publication: ask its catalogue where it is
            key, url = profile.locate(gateway)
        else:
            key, url = profile.key(today), profile.url()
        return key, url, f"{profile.filename}-{key}{profile.extension}"
    return find


def quality_for(profile: Profile, stage: str, today: date):
    """For a source on trial: a fresh quality measure per attempt (lc_ingest.quality), with the registration-number
    schemes the source declares (config/sources.yaml number_schemes). Production: none."""
    if stage != "trial":
        return None
    from lc_core.sources import number_schemes
    from lc_core.status import load as load_statuses
    from lc_ingest.quality import Quality

    try:
        statuses = load_statuses()
    except Exception:  # noqa: BLE001 - a trial still measures everything else; statusUnmapped is then None
        statuses = None
    schemes = number_schemes(profile.source)  # a bad pattern fails here, loudly, as any registry error
    return lambda: Quality(profile.source, statuses=statuses, today=today, schemes=schemes)


def run(profile: Profile, gateway, store, today=None, gate=None, allowlist=None, log=log, stage=None) -> str:
    """Process the register's file, or each of its files in turn. The outcome of the first that isn't done stops the rest.
    A source on trial (config/sources.yaml) only measures its data's quality, into ``store`` (trials/<source>/)."""
    from lc_core.sources import stage as stage_of

    today = today or date.today()
    allowlist = allowlist or AllowList.load()
    stage = stage or stage_of(profile.source)
    quality = quality_for(profile, stage, today)
    code = code_version() if stage == "trial" else None
    outcome = "already-done"
    for part in profile.parts or (None,):
        outcome = run_ingest(gateway=gateway, store=store, gate=gate or gate_for(profile), find=find_for(profile, today, part, code),
                             read=profile.read, mapper=profile.record, source=profile.source,
                             maker=f"ingestion@{profile.store}", allowlist=allowlist, log=log, quality=quality,
                             fetch=profile.fetch)
        if outcome not in ("done", "already-done"):
            break
    return outcome


FAILED_OUTCOMES = ("denied", "held")  # a trial run that ended without measuring; an exception counts too
# A source whose owner-entered credential isn't set yet (lc_core.credentials; the gateway refuses with this rule): the
# run waits, cleanly. It isn't the source failing, so it never counts towards a trial's failed days, and the job
# exits 0. The Data sources page shows "not set" and the waiting run until the owner sets it.
# A gateway from before sftp_hosts (its deploy still under way when the job's first run starts) waits the same way.
# So does a gateway that can't read the credential yet (its access comes with the bootstrap rerun: the first run of
# 2026-12-24 started before it, PermissionDenied).
WAITING_RULES = ("sftp-credential-missing", "sftp-not-served", "credential-unreadable")
# The last login's result for a source with a credential, from the rule its run ended with (or a run that measured).
LOGIN_RESULT = {"sftp-credential-missing": "missing", "sftp-login-refused": "refused"}


def settle(source: str, outcome: str, ended: dict):
    """(outcome, event): a run refused only because its credential isn't set yet (or the gateway doesn't serve
    sftp:// yet) becomes ``waiting``, with an event saying so; any other outcome is left as it is."""
    if outcome != "denied" or ended.get("rule") not in WAITING_RULES:
        return outcome, None
    rule = ended.get("rule")
    event, why = {
        "sftp-credential-missing": ("waiting-for-credential",
                                    "the owner hasn't set its credential on the admin page (Data sources) yet"),
        "credential-unreadable": ("waiting-for-credential-access",
                                  "the gateway can't read the credential yet (the bootstrap rerun gives it access)"),
    }.get(rule, ("waiting-for-gateway", "the gateway doesn't serve sftp:// yet (its deploy may still be under way)"))
    return "waiting", {"event": event, "source": source, "why": why}


def note_login(source: str, store, outcome: str, ended: dict, now: str = None, log=log) -> None:
    """For a source that declares a credential: write its last login's result (ok, refused, missing) beside its
    store, for the admin page. Never a value. Never raises."""
    from lc_core.approvals import registry
    from lc_core.credentials import STATUS_NAME, declaration

    try:
        spec = next((declaration(s) for s in registry() if s.get("id") == source), None)
        if not spec:
            return
        result = LOGIN_RESULT.get(ended.get("rule")) or ("ok" if outcome in ("done", "already-done") else None)
        if result:
            store.write_json(STATUS_NAME, {"lastLogin": {"result": result, "at": now or _now()}})
    except Exception as exc:  # noqa: BLE001
        log({"event": "login-status-unwritten", "source": source, "error": type(exc).__name__})


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def trial_gate(source: str, store, decisions=None, log=log, restart=None, now: str = None) -> bool:
    """Before a trial run: may it run? A source marked invalid stops here until the owner re-approves it
    (lc_core.validity). The mark is written back on every run, so the trial lifecycle rule never takes it.

    First, a fix restarts the count: when the registry's ``trial_restart`` for the source (``restart``, read from
    the registry when None; False for none) differs from the one stored, the failed days so far are dropped
    (``trial-count-restarted``; owner, 2026-12-25)."""
    from lc_core.approvals import load_decisions
    from lc_core.sources import trial_restart
    from lc_core.validity import VALIDITY, gate
    from lc_core.validity import restart as restart_count

    decisions = load_decisions() if decisions is None else decisions
    marker = trial_restart(source) if restart is None else (restart or None)
    validity, event = restart_count(store.read_json(VALIDITY), marker, now=now or _now(), source=source)
    if event:
        log(event)
    may, validity, event = gate(validity, decisions.get(source), source)
    if event:
        log(event)
    store.write_json(VALIDITY, validity)
    return may


def trial_note(source: str, store, *, failed: bool, failure: dict = None, now: str = None, threshold: int = None,
               log=log) -> None:
    """After a trial run: record a failed day with its class (ours, outside, owner, unknown), or clear the count; mark
    the source invalid on the day the counted days (all but ours) reach the threshold (lc_core.validity). Never
    raises: this must not hide the run's own result."""
    from lc_core.sources import invalid_after_failed_days
    from lc_core.validity import VALIDITY, note

    try:
        threshold = threshold or invalid_after_failed_days()
        validity, event = note(store.read_json(VALIDITY), failed=failed, failure=failure, now=now or _now(),
                               source=source, threshold=threshold)
        store.write_json(VALIDITY, validity)
        if event:
            log(event)
    except Exception as exc:  # noqa: BLE001
        log({"event": "validity-unwritten", "source": source, "error": type(exc).__name__})


def trial_outcome(source: str, store, outcome: str, ended: dict, log=log, **kw) -> None:
    """Count a trial run that ended without measuring (denied, held); clear the count after one that measured.
    Halted and busy runs say nothing about the source, nor does a denial because the system isn't running."""
    if outcome in ("done", "already-done"):
        trial_note(source, store, failed=False, log=log, **kw)
    elif outcome in FAILED_OUTCOMES and ended.get("rule") != "system-not-running":
        rule = ended.get("rule")
        # The rule and status let lc_core.validity class the day (ours, outside, owner, unknown) by config/issues.yaml.
        trial_note(source, store, failed=True, log=log, **kw,
                   failure={"error": f"{outcome} ({rule})" if rule else outcome, "outcome": outcome,
                            **{k: ended[k] for k in ("rule", "status", "refused") if ended.get(k) is not None},
                            "message": ended.get("reason") or f"the run ended {outcome}"})


def still_down(source: str, hold: dict, failure: dict, component: str, log=log, holds_on=None) -> bool:
    """A held source's one try a day (lc_core.issues): if it failed the way that held it (down, unreachable, refusing
    us), log ``source-unavailable`` (automatic) and return True: the run ends cleanly, so the cycle doesn't retry it
    and a trial doesn't count a failed day. Any other failure is reported as usual."""
    from lc_core import issues

    if not hold or not (holds_on or issues.holds_on)(failure, component):
        return False
    log({"event": "source-unavailable", "source": source, "auto": True, "since": hold.get("since"),
         "error": failure.get("error") or "Denied", **{k: failure[k] for k in ("status", "rule") if failure.get(k) is not None},
         "why": f"held automatically since {hold.get('since')}: still down on today's one try"})
    return True


def cleanup(source: str, bucket, log=log) -> int:
    """LC_CLEANUP=1: a trial that left the registry. Delete its reports, every version, and stop. The deploy
    workflow runs this once, then deletes the job (docs/source-trials.md)."""
    from lc_ingest import trials

    deleted = trials.remove(bucket, source)
    log({"event": "trial-cleaned", "source": source, "objects": deleted, "why": "the trial left the registry"})
    return 0


def main() -> int:
    from google.cloud import storage

    from lc_core.issues import hold_for
    from lc_core.sources import stage as stage_of
    from lc_core.sources import unavailable
    from lc_ingest import trials

    client = storage.Client()
    bucket = os.environ["LC_DATA_BUCKET"]
    if os.environ.get("LC_CLEANUP") == "1":
        return cleanup(os.environ.get("LC_SOURCE", ""), client.bucket(bucket))
    profile = profile_for(os.environ.get("LC_SOURCE", ""))
    gateway = Gateway(os.environ["LC_GATEWAY_URL"], f"job:{profile.job}")
    allowlist = AllowList.load(os.environ["LC_FIELDS_CONFIG"])
    record = Recorder(f"job:{profile.job}", log)
    on_trial = stage_of(profile.source) == "trial"
    # A trial keeps only its reports, apart from every store; production writes the source's store.
    store = GcsStore(bucket, f"{TRIALS}/{profile.source}" if on_trial else profile.store)
    hold, component = None, "trial" if on_trial else "source"
    trial = {}  # a trial's run for the decision log: when it started, how it ended (owner, 2026-12-28)
    try:
        if on_trial and not trial_gate(profile.source, store, log=record):
            return 0  # marked invalid: not processed until the owner re-approves it (lc_core.validity)
        down = unavailable(profile.source, date.today())
        if down:  # the publisher announced an outage: its host is left alone, and nothing counts as a failure
            record({"event": "source-unavailable", "source": profile.source, **down})
            return 0
        # Down on every try of an earlier day: held by the check-in (lc_core.issues). One try a day; the hold lifts by
        # itself the first day the source answers.
        hold = hold_for(profile.source)
        if hold:
            record({"event": "source-held-try", "source": profile.source, "since": hold.get("since")})
        if not on_trial:  # promoted (or never on trial): whatever a trial left is deleted, within a day of promotion
            deleted = trials.remove(client.bucket(bucket), profile.source)
            if deleted:
                record({"event": "trial-cleaned", "source": profile.source, "objects": deleted, "why": "promoted"})
        if on_trial:
            trial.update(started=time.monotonic(), outcome="failed")
            record.now({"event": "trial-started", "source": profile.source}, client.bucket(log_bucket_name(bucket)),
                       "trial-started")
        ended = {}  # the event a run that didn't measure ended with (its rule and reason), for the invalid mark

        def logged(event):
            if event.get("event") in FAILED_OUTCOMES:
                ended.update(event)
            if event.get("event") == "measured":
                trial["records"] = event.get("records")
            record(event)

        with lease(client.bucket(bucket), profile.job):
            outcome = run(profile, gateway, store, allowlist=allowlist, log=logged)
        trial.update(outcome=outcome, why=ended.get("reason"))
        note_login(profile.source, store, outcome, ended, log=record)
        outcome, waiting_event = settle(profile.source, outcome, ended)
        if waiting_event:
            record(waiting_event)
            trial.update(outcome=outcome)
        if outcome == "denied" and still_down(profile.source, hold, {"error": "Denied", **ended}, component, log=record):
            trial.update(outcome="still down")
            return 0
        health.note(store, outcome=outcome, log=record)  # a browser fallback reads it (ingest_browser)
        if profile.tidy:  # an owner-supplied source: its processed bundles go (lc_ingest.owner_supplied)
            profile.tidy(client.bucket(bucket), profile.source, store.read_manifest()["processed"],
                         production=not on_trial and outcome in ("done", "already-done"), log=record)
        if on_trial:
            trial_outcome(profile.source, store, outcome, ended, log=record)
        if on_trial and outcome in ("done", "already-done"):
            # A live trial's reports are rewritten every run, so the safety-net lifecycle rule never takes them.
            record({"event": "trial-refreshed", "source": profile.source,
                    "objects": trials.refresh(client.bucket(bucket), profile.source)})
    except Busy as exc:
        record({"event": "busy", "reason": str(exc)})
        outcome = "busy"
        trial.update(outcome=outcome)
    except Exception as exc:
        failed = failure(exc)
        trial.update(outcome="failed", why=": ".join(filter(None, (failed["error"], failed["message"]))))
        if not isinstance(exc, SystemHalted) and still_down(profile.source, hold, failed, component, log=record):
            trial.update(outcome="still down")
            return 0
        record(failed)
        health.note(store, failure=failed, log=record)
        if on_trial and not isinstance(exc, SystemHalted):  # a system problem (e.g. approvals unreadable), not the source's
            trial_note(profile.source, store, failed=True, failure=failed, log=record)
        raise
    finally:
        if "started" in trial:
            took = round(time.monotonic() - trial.pop("started"))
            record({"event": "trial-finished", "source": profile.source, "seconds": took,
                    **{k: v for k, v in trial.items() if v is not None}})
        record.write(client.bucket(log_bucket_name(bucket)))
    return 0 if outcome in ("done", "already-done", "halted", "busy", "waiting") else 1


if __name__ == "__main__":
    sys.exit(main())
