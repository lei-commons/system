"""The issue register: every outcome that isn't ok, tracked until the part that failed works again.

Owner, 2026-12-25: "you need to have a monitoring mechanism to track errors, log them for action in terms of any
software/system fixes, and auto-fix them as part of daily cycles". The final check-in (services/checkin) observes
the day: one observation per part of the system (a source, a trial, the snapshot, the pilot, a GitHub workflow...),
either ok or failing with its error type, HTTP status or conduct rule. ``update`` folds the day's observations into
the register:

- a failing observation opens an issue, keyed by its part and its kind of failure (never a message), or refreshes
  the open one; config/issues.yaml's rules give it a class (outside, ours, owner) and a next step;
- an ok observation closes every open issue of that part;
- a source failing for outside reasons (down, unreachable, refusing us) on every try of a day is held: from the next
  cycle its job makes one try a day (``hold_for``, services/ingest_bulk) and the hold lifts the first day it works;
- issues the owner should hear about (class owner, or ours lasting) come back as alerts, once each.

The register lives in the control bucket, ``issues.json`` beside ``state.json``: the check-in writes it, the admin
page's Issues tab and the ingestion jobs read it. Everything in it is names, classes, states, dates, counts, error
types and HTTP statuses, never a record or an error's message, like the check-in's own report. Each open issue's
evidence for the day (its job's events and the exception's frames, scrubbed: services/checkin/checkin/evidence.py)
goes to ``issues/<key>/<day>.json`` (docs/issues.md).

Only persistent problems are observed as failing: what came right within the day (a later try, a recovery run) is
observed as ok and never becomes an issue (owner, 2026-12-25).
"""

from __future__ import annotations

import json
import os
import re
from datetime import date
from pathlib import Path

import yaml

DEFAULT_PATH = Path(__file__).resolve().parents[3] / "config" / "issues.yaml"
OBJECT = "issues.json"  # in the control bucket, beside state.json: the register, the index of the evidence
EVIDENCE_PREFIX = "issues/"  # issues/<key>/<day>.json: each open issue's evidence for the day
CLASSES = ("outside", "ours", "owner")  # what recovered within the day is never an issue (owner, 2026-12-25)
STATE_OF = {"outside": "auto-handling", "ours": "open", "owner": "waiting-on-owner"}
FIELDS = ("component", "state", "error", "status", "rule", "refused", "outcome", "waiting", "auto", "workflow")
HELD_COMPONENTS = ("source", "trial")


class IssuesConfigError(ValueError):
    pass


def load(path=None) -> dict:
    """config/issues.yaml, checked: every rule has a known class and a `when` of known fields."""
    path = path or os.environ.get("LC_ISSUES_CONFIG") or DEFAULT_PATH
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    rules = data.get("rules") or []
    if not rules or rules[-1].get("when") not in ({}, None):
        raise IssuesConfigError("issues.rules must end with a catch-all rule (when: {})")
    for i, rule in enumerate(rules):
        if rule.get("class") not in CLASSES:
            raise IssuesConfigError(f"issues.rules[{i}]: class must be one of {CLASSES}")
        unknown = set(rule.get("when") or {}) - set(FIELDS)
        if unknown:
            raise IssuesConfigError(f"issues.rules[{i}]: unknown fields {sorted(unknown)}")
        if not str(rule.get("action") or "").strip():
            raise IssuesConfigError(f"issues.rules[{i}]: needs an action")
    for name, low in (("escalate_after_days", 1),):
        value = (data.get("holds") or {}).get(name)
        if not isinstance(value, int) or value < low:
            raise IssuesConfigError(f"issues.holds.{name} must be a whole number of days, at least {low}")
    for section, name in (("alert", "ours_after_days"), (None, "closed_kept_days"), (None, "stale_after_days")):
        value = (data.get(section) or {}).get(name) if section else data.get(name)
        if not isinstance(value, int) or value < 1:
            raise IssuesConfigError(f"issues.{section + '.' if section else ''}{name} must be a whole number, at least 1")
    return data


def _one(value, want) -> bool:
    if want is None:
        return value is None
    if isinstance(want, str) and re.fullmatch(r"\dxx", want):
        return isinstance(value, int) and not isinstance(value, bool) and value // 100 == int(want[0])
    return value == want


def _matches(outcome: dict, when: dict) -> bool:
    for name, want in (when or {}).items():
        wants = want if isinstance(want, list) else [want]
        if not any(_one(outcome.get(name), w) for w in wants):
            return False
    return True


def classify(outcome: dict, config: dict) -> dict:
    """{class, hold, action} for one failing outcome: the first rule of config/issues.yaml that matches it."""
    rule = next(r for r in config["rules"] if _matches(outcome, r.get("when") or {}))
    action = str(rule["action"])
    for name in ("status", "error", "rule"):
        action = action.replace("{" + name + "}", str(outcome.get(name) if outcome.get(name) is not None else "no answer"))
    return {"class": rule["class"], "hold": bool(rule.get("hold")), "action": action}


def explicit_class(outcome: dict, config: dict):
    """The class the first rule before the catch-all gives ``outcome``, or None when only the catch-all (the last
    rule, ``when: {}``) matches. A trial's failed day reads an unnamed fault as unknown, which counts towards its
    invalid mark, rather than as ours, which doesn't (lc_core.validity; owner, 2026-12-25)."""
    return next((r["class"] for r in config["rules"][:-1] if _matches(outcome, r.get("when") or {})), None)


def _tag(text) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(text)).strip("-")[:60] or "failed"


def kind(outcome: dict) -> str:
    """The kind of failure, for the issue's key: an error type with its HTTP status or conduct rule, a waiting state,
    or the outcome's state. Never a message."""
    if outcome.get("waiting"):
        return _tag(outcome["waiting"])
    error = outcome.get("error")
    if outcome.get("rule"):
        return _tag(f"{error or 'Denied'}-{outcome['rule']}")
    if error and outcome.get("status") is not None:
        return _tag(f"{error}-{outcome['status']}")
    if error:
        return _tag(error)
    return _tag(outcome.get("state") or "failed")


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def update(register: dict, observations: list, day: str, config: dict, now: str) -> tuple:
    """Fold the day's observations into ``register`` (changed in place and returned) -> (register, events, alerts).

    Each observation: ``scope`` (the part, e.g. "source:au-asic"), ``component``, ``subject``, ``label``, ``ok``,
    and for a failing one the outcome's fields (config/issues.yaml ``when``), ``detail`` (counts and states), and for
    a source its ``job`` and ``image``. Running it twice for the same day changes nothing more."""
    issues = register.setdefault("issues", {})
    holds = register.setdefault("holds", {})
    events, alerts = [], []
    hold_images = set((config.get("holds") or {}).get("images") or [])
    escalate = config["holds"]["escalate_after_days"]
    ours_after = config["alert"]["ours_after_days"]

    def close(issue, why):
        issue.update(state="closed", closed=day, closedWhy=why)
        events.append({"event": "issue-closed", "key": issue["key"], "class": issue["class"], "subject": issue["subject"],
                       "days": issue["daysSeen"], "why": why})

    def lift(subject, why):
        if subject in holds:
            hold = holds.pop(subject)
            events.append({"event": "hold-lifted", "source": subject, "since": hold.get("since"), "why": why})

    for o in observations:
        scope = o["scope"]
        mine = [i for i in issues.values() if i["scope"] == scope and i["state"] != "closed"]
        if o.get("ok"):
            for issue in mine:
                close(issue, "works again")
            if o.get("component") in HELD_COMPONENTS:
                lift(o["subject"], "the source answered")
            continue
        outcome = {k: o.get(k) for k in FIELDS}
        hold = holds.get(o["subject"]) if o.get("component") in HELD_COMPONENTS else None
        # A held source's daily try that found it still down continues the issue that held it.
        key = hold["key"] if hold and o.get("state") == "unavailable" and o.get("auto") else f"{scope}:{kind(outcome)}"
        decided = classify(outcome, config)
        issue = issues.get(key)
        if issue is None or issue["state"] == "closed":
            issue = {"key": key, "scope": scope, "component": o.get("component"), "subject": o.get("subject"),
                     "label": o.get("label") or o.get("subject"), "firstSeen": day, "lastSeen": day, "daysSeen": 1}
            issues[key] = issue
            events.append({"event": "issue-opened", "key": key, "class": decided["class"], "subject": issue["subject"],
                           "why": decided["action"]})
        elif issue["lastSeen"] != day:
            issue.update(lastSeen=day, daysSeen=issue["daysSeen"] + 1)
        if not (hold and key == hold["key"]):  # a held source's issue keeps the class and step that held it
            issue.update({"class": decided["class"], "action": decided["action"]})
        issue.update(state=STATE_OF[issue["class"]], detail=o.get("detail") or {}, updated=now)
        if o.get("job"):
            issue["job"] = o["job"]  # whose logs hold the evidence (services/checkin/checkin/evidence.py)
        for other in mine:
            if other["key"] != key:
                close(other, f"now {kind(outcome)}")
        if (decided["hold"] and not hold and o.get("component") in HELD_COMPONENTS and o.get("state") == "failed"
                and o.get("image") in hold_images):
            hold = holds[o["subject"]] = {"since": day, "key": key, "job": o.get("job"), "why": decided["action"]}
            events.append({"event": "source-held", "source": o["subject"], "key": key, "why": decided["action"]})
        if hold and key == hold["key"]:
            issue["held"] = hold["since"]
            age = _days(hold["since"], day)
            if age >= escalate and issue["class"] != "owner":
                issue.update({"class": "owner", "state": STATE_OF["owner"],
                              "action": f"held for {age} days: check the source's site (moved, closed, new terms?) and "
                                        "set an announced outage in config/sources.yaml, fix the download, or drop the source"})
                events.append({"event": "issue-escalated", "key": key, "subject": issue["subject"], "days": age})
        if not issue.get("alerted") and (issue["class"] == "owner" or (issue["class"] == "ours" and issue["daysSeen"] >= ours_after)):
            issue["alerted"] = day
            alerts.append({k: issue.get(k) for k in ("key", "label", "class", "daysSeen", "action")})
    seen = {o["scope"] for o in observations}
    for issue in issues.values():  # a part no longer observed at all (a source left the registry): closed in time
        if issue["state"] != "closed" and issue["scope"] not in seen and _days(issue["lastSeen"], day) >= config["stale_after_days"]:
            close(issue, "not seen since " + issue["lastSeen"])
            if issue["component"] in HELD_COMPONENTS:
                lift(issue["subject"], "not seen since " + issue["lastSeen"])
    for key in [k for k, i in issues.items() if i["state"] == "closed" and _days(i["closed"], day) > config["closed_kept_days"]]:
        del issues[key]
    register.update(version=1, day=day, updated=now)
    return register, events, alerts


def counts(register: dict) -> dict:
    """Open issues by class: {"open": n, "ours": n, ...}."""
    out = {"open": 0}
    for issue in (register or {}).get("issues", {}).values():
        if issue["state"] != "closed":
            out["open"] += 1
            out[issue["class"]] = out.get(issue["class"], 0) + 1
    return out


def open_issues(register: dict) -> list:
    """The open issues, the owner's first, then the oldest."""
    order = {"owner": 0, "ours": 1, "outside": 2}
    found = [i for i in (register or {}).get("issues", {}).values() if i["state"] != "closed"]
    return sorted(found, key=lambda i: (order.get(i["class"], 9), i["firstSeen"], i["key"]))


def evidence_name(key: str, day: str) -> str:
    """Where an open issue's evidence for ``day`` lives in the control bucket: issues/<key>/<day>.json (docs/issues.md).
    A key is a part and a kind of failure, e.g. source:au-asic:FetchError-503 (letters, digits, '.', '_', '-', ':')."""
    return f"{EVIDENCE_PREFIX}{key}/{day}.json"


# ---- the jobs' side: is my source held? ---------------------------------------------------------------------------

def register_uri(env=None) -> str:
    """gs://<control bucket>/issues.json, beside the control state (LC_CONTROL_STATE_URI), or LC_ISSUES_URI."""
    env = os.environ if env is None else env
    if env.get("LC_ISSUES_URI"):
        return env["LC_ISSUES_URI"]
    state = env.get("LC_CONTROL_STATE_URI", "")
    return state.rsplit("/", 1)[0] + "/" + OBJECT if "/" in state else ""


def read_register(uri: str) -> dict:
    if uri.startswith("gs://"):
        from google.cloud import storage  # imported lazily; not needed in CI

        bucket, _, name = uri[5:].partition("/")
        blob = storage.Client().bucket(bucket).blob(name)
        return json.loads(blob.download_as_bytes()) if blob.exists() else {}
    return json.loads(Path(uri).read_text(encoding="utf-8")) if Path(uri).exists() else {}


def hold_for(source_id: str, env=None, read=read_register):
    """The source's automatic hold ({since, key, why}) or None. Never raises: a register that can't be read means a
    normal run (the retry rounds), which is what the source got before holds existed."""
    try:
        uri = register_uri(env)
        return ((read(uri) if uri else {}).get("holds") or {}).get(source_id)
    except Exception:  # noqa: BLE001
        return None


def holds_on(failure: dict, component: str, config: dict = None) -> bool:
    """Whether a run that ended with ``failure`` (a ``failed`` or ``denied`` event) failed for a reason that holds its
    source (config/issues.yaml `hold: true`): down, unreachable, refusing us."""
    config = config or load()
    outcome = {"component": component, "state": "failed", "error": failure.get("error") or ("Denied" if failure.get("rule") else None),
               "status": failure.get("status"), "rule": failure.get("rule"), "refused": failure.get("refused")}
    return classify(outcome, config)["hold"]
