"""Carrying out the owner's actions, for the site's admin area.

Each action needs, at the moment it is taken: the owner's IAP login (checked by
the caller), a reason, and a fresh authenticator code (lc_core.totp; a code
works once, system-wide). Then it writes the control state or the source
approvals, only if they haven't changed since they were read, or starts a job.
Every attempt that reaches a decision is recorded in the decision log, chained with
every other event of the day (lc_core.decisions.write_events; the owner shows as "owner", never their email).

Changes to the sources registry (add, edit, remove, a suggestion for Claude;
lc_core.source_edits) are checked before the code is: a form with a mistake
answers 400 and leaves the code unused. Their reason is optional (it defaults to
what changed). The decision log records which fields changed, never their
values: the values and their history stay in the control bucket.

Edits to a source's licence record (``licence-edit``; lc_core.licence_edits, the
runtime overlay of licence pass-through §3.2) follow the same steps, in their own
file (``licence-edits.json``). Their decision-log event also carries each changed
field's old and new value (design §3.2: who, when, field, old and new value): they
are the licence terms everything publishes, never personal data.

A source's credential (``credential-set:<source>``; lc_core.credentials) is the one
action whose values are never written anywhere but Secret Manager: not the control
bucket, not the decision log, not the site's log. The log records who set it, when,
which fields, and the secret version it became.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import credentials, licence_edits, source_edits
from .actions import (CREDENTIAL_ACTION, EDIT_ACTIONS, LICENCE_ACTION, RETRY_ACTION, SOURCE_ACTIONS, Refused, apply, catalogue, known, load_test_settings, probe_url,
                      source_catalogue)
from .approvals import decide, effective
from .validity import state as validity_state

MAX_REASON = 300
PROBE_JOB = "ingest-gleif"  # the probe runs in this job's sealed network, identity and gateway
LOAD_TEST_JOB = "load-db"  # the only job that can reach the serving database
LOAD_TEST_TIMEOUT = "18000s"  # as the load-test workflow allowed: building tens of millions of rows takes hours


class Conflict(Exception):
    """What the action changes was changed meanwhile; try again."""


@dataclass
class Outcome:
    status: int  # an HTTP status: 200, 400, 403, 404, 409, 502
    message: str
    event: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == 200


class GoogleBackend:
    """The control state, the source approvals, the cycle's jobs and the decision log, in GCP."""

    def __init__(self, project: str, region: str):
        import google.auth
        from google.auth.transport.requests import AuthorizedSession
        from google.cloud import storage

        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        self._http = AuthorizedSession(credentials)
        self._storage = storage.Client(project=project)
        self.project, self.region = project, region

    def _control(self, name):
        return self._storage.bucket(f"{self.project}-control").blob(name)

    def _read(self, name, missing):
        from google.api_core.exceptions import NotFound

        blob = self._control(name)
        try:
            blob.reload()
        except NotFound:
            return missing, 0
        try:
            return json.loads(blob.download_as_bytes(if_generation_match=blob.generation)), blob.generation
        except ValueError:
            return None, blob.generation

    def _write(self, name, data, generation):
        from google.api_core.exceptions import PreconditionFailed

        try:
            self._control(name).upload_from_string(json.dumps(data, indent=2, sort_keys=True) + "\n",
                                                   content_type="application/json", if_generation_match=generation)
        except PreconditionFailed as exc:
            raise Conflict("it changed meanwhile; try again") from exc

    def read_state(self):
        return self._read("state.json", None)

    def write_state(self, state, generation):
        self._write("state.json", state, generation)

    def read_approvals(self):
        data, generation = self._read("source-approvals.json", {})
        return (data or {}), generation

    def write_approvals(self, decisions, generation):
        self._write("source-approvals.json", decisions, generation)

    def read_validity(self, source: str):
        """A source on trial's validity mark (trials/<source>/validity.json in the data bucket; lc_core.validity)."""
        from google.api_core.exceptions import NotFound

        from .validity import validity_name

        try:
            data = self._storage.bucket(f"{self.project}-data").blob(validity_name(source)).download_as_bytes()
        except NotFound:
            return {}
        return json.loads(data)

    def read_edits(self):
        """(edits, generation); edits is None if the file can't be parsed."""
        data, generation = self._read(source_edits.EDITS_NAME, {})
        return (data if isinstance(data, dict) else None), generation

    def write_edits(self, edits, generation):
        self._write(source_edits.EDITS_NAME, edits, generation)

    def read_licence_edits(self):
        """(overlay, generation) of the licence overlay; overlay is None if the file can't be parsed."""
        data, generation = self._read(licence_edits.EDITS_NAME, {})
        return (data if isinstance(data, dict) else None), generation

    def write_licence_edits(self, overlay, generation):
        self._write(licence_edits.EDITS_NAME, overlay, generation)

    def add_credential(self, source: str, values: dict) -> str:
        """A new version of the source's credential secret (lc_core.credentials); returns the version number."""
        if not hasattr(self, "_credentials"):
            self._credentials = credentials.SecretStore(self.project)
        return self._credentials.add(source, values)

    def run_job(self, job: str, args: list = None, env: dict = None, timeout: str = None) -> str:
        """Start one execution of ``job``; with ``args``, ``env`` or ``timeout``, overridden for this run only
        (the caller needs run.jobs.runWithOverrides on that job)."""
        url = f"https://run.googleapis.com/v2/projects/{self.project}/locations/{self.region}/jobs/{job}:run"
        body = {}
        if args or env or timeout:
            container = {}
            if args:
                container["args"] = list(args)
            if env:
                container["env"] = [{"name": k, "value": str(v)} for k, v in env.items()]
            body = {"overrides": {"containerOverrides": [container] if container else [], "taskCount": 1}}
            if timeout:
                body["overrides"]["timeout"] = timeout
        response = self._http.post(url, json=body, timeout=30)
        if response.status_code == 403:
            raise PermissionError(f"not allowed to start {job}")
        response.raise_for_status()
        return ((response.json().get("metadata") or {}).get("name") or "").rsplit("/", 1)[-1]

    def record(self, event: dict) -> None:
        from .decisions import write_events

        write_events(self._storage.bucket(f"{self.project}-decision-log"), [event], label="admin")


def current_registry(backend, registry: list) -> list:
    """The registry with the owner's edits laid over it; the base alone if the edits can't be read."""
    try:
        edits, _ = backend.read_edits()
    except Exception:
        return registry
    return source_edits.merged(registry, edits or {})


def offered(backend, sources: list, registry: list, action: str):
    """The action as the catalogue describes it now, or None if it doesn't apply now."""
    if action.partition(":")[0] in SOURCE_ACTIONS:
        registry = current_registry(backend, registry)
        decisions, _ = backend.read_approvals()
        choices = source_catalogue(registry, effective(registry, decisions))
    else:
        state, _ = backend.read_state()
        choices = catalogue(sources, state)
    return next((a for a in choices if a["id"] == action), None)


def _plan_edit(backend, kind: str, name: str, edits: dict, registry: list, data: dict, actor: str, now: str):
    """(new edits, subject id, message, default reason, event details). Raises source_edits.Invalid."""
    data = data or {}
    fields = data.get("fields") or {}
    if not isinstance(fields, dict):
        raise source_edits.Invalid("fields must be an object")
    if kind == LICENCE_ACTION:  # ``edits`` is the licence overlay here
        new, changed, before, after = licence_edits.edit(edits, registry, name, fields, actor, now)
        title = next((s.get("name") for s in registry if s.get("id") == name), None) or name
        values = {f"old.{k}": json.dumps(before[k], ensure_ascii=False) for k in changed} | \
            {f"new.{k}": json.dumps(after[k], ensure_ascii=False) for k in changed}
        return new, name, (f"Saved the licence of {title}: {', '.join(changed)}. It is copied to the registry by "
                           "pull request; until then this edit governs."), \
            f"licence edited: {', '.join(changed)}", {"fields": ", ".join(changed), **values}
    if kind == "source-add":
        new, sid = source_edits.add(edits, registry, fields, actor, now)
        return new, sid, f"Added {new['sources'][sid]['fields']['name']} ({sid}); it is pending until you approve it.", \
            f"added {sid}", {"fields": sorted(new["sources"][sid]["fields"])}
    merged = {s["id"]: s for s in source_edits.merged(registry, edits)}
    title = (merged.get(name) or {}).get("name") or name
    if kind == "source-edit":
        new, changed = source_edits.edit(edits, registry, name, fields, actor, now)
        return new, name, f"Saved {title}: {', '.join(changed)}.", f"edited {', '.join(changed)}", {"fields": changed}
    if kind == "source-hint":
        new = source_edits.hint(edits, registry, name, data.get("hint"), actor, now)
        text = new["sources"][name]["hint"]
        message = f"Saved your suggestion for {title}." if text else f"Cleared the suggestion for {title}."
        return new, name, message, "suggestion for Claude " + ("updated" if text else "cleared"), {"hint_chars": len(text)}
    if kind == "source-remove":
        decisions, _ = backend.read_approvals()
        if effective(list(merged.values()), decisions).get(name, {}).get("status") == "approved":
            raise source_edits.Invalid(f"{title} is approved: deny it or keep it pending first, then remove it")
        new = source_edits.remove(edits, registry, name, actor, now)
        return new, name, f"Removed {title}.", "removed", {}
    raise source_edits.Invalid("not an edit")


def _perform_credential(*, backend, verifier, secret, registry, action, name, reason, code, email, now, trigger, data,
                        log):
    """Store the owner's credential for a source. The values go to Secret Manager only."""
    source = next((s for s in registry if s.get("id") == name), None)
    try:
        spec = credentials.declaration(source or {})
        if spec is None:
            return Outcome(404, "That source doesn't take a credential.")
        values = credentials.validate(spec, (data or {}).get("credential"))  # the form, before the code
    except credentials.Invalid as exc:
        return Outcome(400, f"Nothing saved: {exc}.")
    if not secret:
        return Outcome(403, "The second factor isn't set up yet: set it up on the admin page's Second factor tab first.")
    if not verifier.verify(secret, (code or "").strip()):
        _refused(backend, action, name, email, now, trigger, log)
        if verifier.locked():
            return Outcome(403, "Too many wrong codes. Wait five minutes, then try again.")
        return Outcome(403, "That code didn't work, or it was already used. Enter the code your app shows now.")
    title = (source or {}).get("name") or name
    event = {"ts": now, "actor": f"owner:{email}", "action": action, "subject": f"source {name}", "trigger": trigger,
             "reason": reason or f"{spec['kind']} entered", "decision": "done", "component": name, "change": "credential",
             "kind": spec["kind"], "fields": ", ".join(spec["fields"])}
    try:
        version = backend.add_credential(name, values)
    except Exception as exc:  # the message names the error's type only: an exception could quote what was sent
        event.update(decision="failed", reason=f"{event['reason']} ({type(exc).__name__})")
        _record(backend, event, log)
        log({"event": "action-failed", "action": action, "error": type(exc).__name__})
        if type(exc).__name__ == "NotFound":
            return Outcome(503, f"The credential's secret for {title} doesn't exist yet: the owner's bootstrap rerun "
                                "creates it. Nothing was saved.", event)
        return Outcome(502, f"It didn't work ({type(exc).__name__}); nothing was saved.", event)
    event.update(version=str(version))
    _record(backend, event, log)
    return Outcome(200, f"Saved the {spec['kind']} for {title} (version {version}). It is used from the next run; "
                        "the page shows the last login's result after it.", event)


def _perform_edit(*, backend, verifier, secret, registry, action, kind, name, reason, code, email, now, trigger, data, log):
    actor = f"owner:{email}"
    # Licence edits have their own file (the overlay every publisher reads); the others go to the source edits.
    read, write = ((backend.read_licence_edits, backend.write_licence_edits) if kind == LICENCE_ACTION
                   else (backend.read_edits, backend.write_edits))
    try:
        edits, _ = read()
    except Exception as exc:
        return Outcome(503, f"Your earlier edits can't be read right now ({type(exc).__name__}), so nothing was changed.")
    if edits is None:
        return Outcome(503, "The edits file can't be read, so nothing was changed (it would be overwritten).")
    try:  # check the form before the code, so a mistake doesn't use the code up
        _, subject, _, default_reason, _ = _plan_edit(backend, kind, name, edits, registry, data, actor, now)
    except source_edits.Invalid as exc:
        return Outcome(400, f"Nothing saved: {exc}.")
    if not secret:
        return Outcome(403, "The second factor isn't set up yet: set it up on the admin page's Second factor tab first.")
    if not verifier.verify(secret, (code or "").strip()):
        _refused(backend, action, name, email, now, trigger, log)
        if verifier.locked():
            return Outcome(403, "Too many wrong codes. Wait five minutes, then try again.")
        return Outcome(403, "That code didn't work, or it was already used. Enter the code your app shows now.")
    reason = reason or default_reason
    event = {"ts": now, "actor": actor, "action": action, "subject": f"source {subject}", "trigger": trigger,
             "reason": reason, "decision": "done", "component": subject,
             "change": "licence" if kind == LICENCE_ACTION else kind.removeprefix("source-")}
    try:
        edits, generation = read()  # again, with the generation the write must match
        if edits is None:
            raise Conflict("the edits file became unreadable")
        new, subject, message, _, details = _plan_edit(backend, kind, name, edits, registry, data, actor, now)
        event.update(details, subject=f"source {subject}", component=subject)
        write(new, generation)
    except source_edits.Invalid as exc:
        event.update(decision="rejected", reason=f"{reason} (refused: {exc})")
        _record(backend, event, log)
        return Outcome(409, f"Nothing saved: {exc}.", event)
    except Conflict as exc:
        event.update(decision="failed", reason=f"{reason} (conflict)")
        _record(backend, event, log)
        return Outcome(409, f"Nothing saved: {exc}", event)
    except Exception as exc:
        event.update(decision="failed", reason=f"{reason} ({type(exc).__name__})")
        _record(backend, event, log)
        log({"event": "action-failed", "action": action, "error": type(exc).__name__})
        return Outcome(502, f"It didn't work: {type(exc).__name__}: {str(exc)[:200]}", event)
    _record(backend, event, log)
    return Outcome(200, message, event)


def perform(*, backend, verifier, secret: str, sources: list, registry: list, action: str, reason: str, code: str,
            email: str, now: str, trigger: str, log=lambda record: None, data: dict = None) -> Outcome:
    """Check and carry out one owner action. ``now`` is an ISO time, ``trigger`` says where it came from.

    ``registry`` is the sources registry from git; the owner's edits are read and laid over it here.
    ``data`` carries a registry change's ``fields`` or ``hint``.
    """
    reason = " ".join((reason or "").split())[:MAX_REASON]
    kind, _, name = action.partition(":")
    base = registry
    if kind in SOURCE_ACTIONS or kind in EDIT_ACTIONS or kind in (RETRY_ACTION, CREDENTIAL_ACTION):
        registry = current_registry(backend, registry)
    if not known(sources, action, registry):
        return Outcome(404, "That isn't an action this system offers.")
    if kind == CREDENTIAL_ACTION:
        try:
            return _perform_credential(backend=backend, verifier=verifier, secret=secret, registry=registry,
                                       action=action, name=name, reason=reason, code=code, email=email, now=now,
                                       trigger=trigger, data=data, log=log)
        except Exception as exc:  # e.g. the code couldn't be checked: fail closed, naming the error's type only
            log({"event": "action-failed", "action": action, "error": type(exc).__name__})
            return Outcome(503, f"The credential couldn't be saved ({type(exc).__name__}), so nothing was done.")
    if kind in EDIT_ACTIONS:
        try:
            return _perform_edit(backend=backend, verifier=verifier, secret=secret, registry=base,
                                 action=action, kind=kind, name=name, reason=reason, code=code, email=email, now=now,
                                 trigger=trigger, data=data, log=log)
        except Exception as exc:  # e.g. the code couldn't be checked: fail closed, with a message
            log({"event": "action-failed", "action": action, "error": type(exc).__name__})
            return Outcome(503, f"The change couldn't be checked ({type(exc).__name__}: {str(exc).splitlines()[0][:120] if str(exc) else ''}), "
                                "so nothing was done.")
    if not reason:
        return Outcome(400, "Say why, for the decision log.")
    if kind == RETRY_ACTION:
        try:
            decisions, _ = backend.read_approvals()
            marked = validity_state(backend.read_validity(name), decisions.get(name))["state"] == "invalid"
        except Exception as exc:  # can't tell: do nothing
            return Outcome(503, f"Its trial's state couldn't be read ({type(exc).__name__}), so nothing was done.")
        if not marked:
            return Outcome(409, "That source isn't marked invalid, so there's nothing to re-approve.")
    if not secret:
        return Outcome(403, "The second factor isn't set up yet: set it up on the admin page's Second factor tab first.")
    try:
        verified = verifier.verify(secret, (code or "").strip())
    except Exception as exc:  # e.g. the shared record of used codes can't be written: fail closed, and say why
        log({"event": "action-code-unchecked", "action": action, "error": type(exc).__name__})
        return Outcome(503, f"The code couldn't be checked ({type(exc).__name__}: {str(exc).splitlines()[0][:120]}), "
                            "so nothing was done.")
    if not verified:
        _refused(backend, action, name, email, now, trigger, log)
        if verifier.locked():
            return Outcome(403, "Too many wrong codes. Wait five minutes, then try again.")
        return Outcome(403, "That code didn't work, or it was already used. Enter the code your app shows now.")
    actor = f"owner:{email}"
    kind, _, name = action.partition(":")
    event = {"ts": now, "actor": actor, "action": action, "subject": "control state", "trigger": trigger,
             "reason": reason, "decision": "done", "component": name}
    try:
        if kind in SOURCE_ACTIONS:
            decisions, generation = backend.read_approvals()
            status = SOURCE_ACTIONS[kind]
            backend.write_approvals(decide(decisions, name, status, actor, now, reason), generation)
            event.update(subject=f"source {name}")
            title = next((r.get("name") for r in registry if r["id"] == name), None) or name
            message = f"{title} is now {status}."
        elif kind == RETRY_ACTION:
            decisions, generation = backend.read_approvals()
            backend.write_approvals(decide(decisions, name, "approved", actor, now, f"re-approved for a new trial: {reason}"),
                                    generation)
            event.update(subject=f"source {name}")
            title = next((r.get("name") for r in registry if r["id"] == name), None) or name
            message = (f"{title} is re-approved: its trial runs again from the next cycle, and is marked invalid again "
                       "if it still fails.")
        elif kind == "run":
            execution = backend.run_job(name)
            event.update(subject=name, run_id=execution)
            message = f"Started {name}" + (f" ({execution})" if execution else "") + "."
        elif kind == "probe":
            url = probe_url(name)
            execution = backend.run_job(PROBE_JOB, args=["python", "-m", "ingest_gleif.probe", url])
            event.update(subject=f"probe {url.split('/')[2]}", component=PROBE_JOB, run_id=execution)
            message = (f"Probing {url.split('/')[2]} through the gateway ({execution or 'started'}). The answer "
                       "appears in the job's log and the status report in a minute or two.")
        elif kind == "load-test":
            records, seconds = load_test_settings(name)
            execution = backend.run_job(LOAD_TEST_JOB, args=["python", "-m", "load_db.loadtest"],
                                        env={"LC_BENCH_RECORDS": records, "LC_BENCH_SECONDS": seconds},
                                        timeout=LOAD_TEST_TIMEOUT)
            event.update(subject="load test", component=LOAD_TEST_JOB, run_id=execution)
            message = (f"Started the load test: {records:,} synthetic records, {seconds} s of mixed load "
                       f"({execution or 'started'}). It takes the daily load's lock, so the two never overlap.")
        else:
            current, generation = backend.read_state()
            new = apply(action, current, actor, now)
            backend.write_state(new, generation)
            paused = ", ".join(new.get("paused_components") or []) or "none"
            message = f"The system is {new['state']}; paused jobs: {paused}."
            if kind == "set-budget":
                event.update(subject="monthly budget", component="budget")
                message = f"The monthly budget is now {new['monthly_budget_usd']:,.2f} USD."
    except Refused as exc:
        event.update(decision="rejected", reason=f"{reason} (refused: {exc})")
        _record(backend, event, log)
        return Outcome(409, str(exc), event)
    except Conflict as exc:
        event.update(decision="failed", reason=f"{reason} (conflict)")
        _record(backend, event, log)
        return Outcome(409, f"Nothing changed: {exc}", event)
    except Exception as exc:
        event.update(decision="failed", reason=f"{reason} ({type(exc).__name__})")
        _record(backend, event, log)
        log({"event": "action-failed", "action": action, "error": type(exc).__name__})
        return Outcome(502, f"It didn't work: {type(exc).__name__}: {str(exc)[:200]}", event)
    _record(backend, event, log)
    return Outcome(200, message, event)


def _refused(backend, action, name, email, now, trigger, log):
    """A wrong or reused code: logged, and kept in the decision log as a rejected attempt (never the code)."""
    log({"event": "action-code-refused", "action": action})
    _record(backend, {"ts": now, "actor": f"owner:{email}", "action": action, "subject": "second factor",
                      "trigger": trigger, "reason": "the code was wrong or already used", "decision": "rejected",
                      "component": name}, log)


def _record(backend, event, log):
    try:
        backend.record(event)
    except Exception as exc:  # the action stands; failing to log it is itself logged
        log({"event": "decision-unrecorded", "action": event["action"], "error": type(exc).__name__})
