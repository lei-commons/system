"""The sources registry (config/sources.yaml): which sources are built, and how.

Everything that lists sources reads it: the site's pages and its source names, the
snapshot (which sources, in what merge order, with what licence and attribution),
the daily cycle's steps (Terraform), the status workflow and the owner's run-a-job actions. So a
new source needs only its entry here.

Every pipeline names its stage (owner, 2026-11-22: "verify and test all the data sources, quality of data,
etc within the test mode before processing them into production database"):
- trial, for a new source (or a completely changed one, as a second pipeline) only: the job, production's own
  image, only measures the data's quality (lc_ingest.quality) and keeps nothing but a small report, after the
  production cycle and never failing it; the snapshot leaves it out;
- production: the snapshot merges it, and it is never measured again. A source moves to production once, by a
  pull request that changes its stage, which the owner approves on the admin page (config/** is sensitive).
See docs/source-trials.md.

A pipeline may declare ``number_schemes``: {scheme name: full-match regex} for a register whose numbers come in
more than one legitimate shape (Colombia's NIT or chamber-matrícula; Germany's court name before the number). A
trial counts the numbers matching each (lc_ingest.quality) and the one-number-shape check accepts 95% matching any
(lc_core.trial_checks). A bad pattern fails the registry's load.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import yaml

DEFAULT_PATH = Path(__file__).resolve().parents[3] / "config" / "sources.yaml"
REQUIRED = ("job", "store", "records_as", "label", "refresh", "dataset", "attribution")
ROLES = ("register", "lei")  # registers' values win in a merge; LEI sources (GLEIF) come last
STAGES = ("trial", "production")


def _path(path):
    return path or os.environ.get("LC_SOURCES_CONFIG") or DEFAULT_PATH


def pipelines(path=None) -> list:
    """The built sources, in file order: id, name, country, licence, cadence, status and the pipeline fields.

    >>> [p["job"] for p in pipelines()][:2]
    ['ingest-gleif', 'ingest-gb']
    """
    data = yaml.safe_load(Path(_path(path)).read_text(encoding="utf-8"))
    out, seen = [], {}
    for source in data.get("sources", []):
        pipeline = source.get("pipeline")
        if not pipeline:
            continue
        missing = [k for k in REQUIRED if k != "attribution" and not pipeline.get(k)]
        if missing or "attribution" not in pipeline:
            raise ValueError(f"source {source['id']}: pipeline is missing {missing or ['attribution']}")
        if pipeline.get("stage") not in STAGES:
            raise ValueError(f"source {source['id']}: pipeline stage must be trial or production (new sources start in trial)")
        role = pipeline.get("role", "register")
        if role not in ROLES:
            raise ValueError(f"source {source['id']}: role must be one of {ROLES}")
        for key in ("job", "store", "records_as"):
            if pipeline[key] in seen.get(key, set()):
                raise ValueError(f"source {source['id']}: another source already uses {key} {pipeline[key]}")
            seen.setdefault(key, set()).add(pipeline[key])
        record_url = pipeline.get("record_url")
        if record_url and not record_url.startswith("https://"):
            raise ValueError(f"source {source['id']}: record_url must be an https address")
        schemes = _number_schemes(source["id"], pipeline.get("number_schemes"))
        out.append({"id": source["id"], "name": source.get("name"), "country": source.get("country"),
                    "licence": source.get("licence"), "cadence": source.get("cadence"), "status": source.get("status"),
                    "url": source.get("url"), "terms_url": source.get("terms_url"), "record_url": record_url,
                    **{k: pipeline[k] for k in REQUIRED}, "relationships": pipeline.get("relationships"), "role": role,
                    "stage": pipeline["stage"], "number_schemes": schemes})
    return out


SCHEMES_MAX = 10  # declared number schemes per source
NO_SCHEME = "(none)"  # lc_ingest.quality's count of the numbers matching no declared scheme


def _number_schemes(source_id: str, config) -> dict | None:
    """A pipeline's ``number_schemes``, checked: a mapping of up to SCHEMES_MAX names to regular expressions that
    compile (each matched against the whole registration number). None when the pipeline declares none."""
    if config is None:
        return None
    if not isinstance(config, dict) or not config:
        raise ValueError(f"source {source_id}: number_schemes must be a non-empty mapping of scheme name to pattern")
    if len(config) > SCHEMES_MAX:
        raise ValueError(f"source {source_id}: number_schemes declares more than {SCHEMES_MAX} schemes")
    for name, pattern in config.items():
        if not isinstance(name, str) or not name.strip() or name == NO_SCHEME:
            raise ValueError(f"source {source_id}: number_schemes has a bad scheme name {name!r}")
        if not isinstance(pattern, str) or not pattern:
            raise ValueError(f"source {source_id}: number_schemes.{name} must be a pattern (a string)")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"source {source_id}: number_schemes.{name} is not a valid pattern ({exc})") from None
    return dict(config)


def number_schemes(source_id: str, path=None) -> dict:
    """The registration-number schemes a source declares ({name: pattern}), {} if none or not in the registry."""
    return next((p["number_schemes"] or {} for p in pipelines(path) if p["id"] == source_id), {})


def merge_order(path=None) -> list:
    """The production sources in merge order: registers (file order), then LEI sources. Trial sources never
    reach the snapshot."""
    built = [p for p in pipelines(path) if p["stage"] == "production"]
    return [p for p in built if p["role"] == "register"] + [p for p in built if p["role"] == "lei"]


def trials(path=None) -> list:
    """The sources on trial (file order): built and run, kept out of the snapshot until promoted."""
    return [p for p in pipelines(path) if p["stage"] == "trial"]


def stage(source_id: str, path=None) -> str | None:
    """A built source's stage (trial or production), or None if it isn't built."""
    return next((p["stage"] for p in pipelines(path) if p["id"] == source_id), None)


def invalid_after_failed_days(path=None) -> int:
    """How many separate failed days mark a source on trial invalid (``trials.invalid_after_failed_days``;
    lc_core.validity). At least 1; 3 if unset."""
    from .validity import DEFAULT_FAILED_DAYS

    data = yaml.safe_load(Path(_path(path)).read_text(encoding="utf-8")) or {}
    value = (data.get("trials") or {}).get("invalid_after_failed_days", DEFAULT_FAILED_DAYS)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("trials.invalid_after_failed_days must be a whole number of days, at least 1")
    return value


def jobs(path=None) -> list:
    """The ingestion jobs of the daily cycle, in file order (build-snapshot and load-db follow them)."""
    return [p["job"] for p in pipelines(path)]


def names(path=None) -> dict:
    """How each source is shown: {id records carry: label}."""
    return {p["records_as"]: p["label"] for p in pipelines(path)}


def unavailable(source_id: str, today, path=None):
    """The source's announced outage (``unavailable: {until, why}`` on its registry entry) if ``today`` is before
    ``until``, else None. A job whose source is unavailable doesn't ask its host at all: it logs
    ``source-unavailable`` and ends cleanly, which neither fails the cycle nor counts as a trial's failed day.
    Set when a publisher announces its service is down (data.gov.au, 2026-12-24: "back online from 9am
    4 January 2027"), and removed, or simply left to expire, once it is back."""
    import datetime as _dt

    data = yaml.safe_load(Path(_path(path)).read_text(encoding="utf-8"))
    source = next((s for s in data.get("sources", []) if s.get("id") == source_id), None)
    entry = (source or {}).get("unavailable")
    if not entry:
        return None
    until = entry.get("until")
    if isinstance(until, str):
        until = _dt.date.fromisoformat(until)
    if not isinstance(until, _dt.date) or not str(entry.get("why") or "").strip():
        raise ValueError(f"source {source_id}: unavailable needs until (a date) and why")
    if today >= until:
        return None
    return {"until": until.isoformat(), "why": str(entry["why"]).strip()}


RESTART_PR = re.compile(r"#[0-9]{1,6}")


def trial_restart(source_id: str, path=None):
    """The source's ``trial_restart: {date, pr, why}`` as {marker, why} (marker: "<date> <pr>", e.g. "2026-12-25 #230"),
    or None. A pull request that fixes a fault of ours behind a trial's failures sets it, or bumps it, on the
    source's registry entry; the trial's job then drops the failed days counted so far (lc_core.validity.restart;
    owner, 2026-12-25: "issues caused by our own code must not eat into a trial's days"). ``date`` is the fix's date,
    ``pr`` the pull request's number, ``why`` the fix in a few words."""
    import datetime as _dt

    data = yaml.safe_load(Path(_path(path)).read_text(encoding="utf-8"))
    source = next((s for s in data.get("sources", []) if s.get("id") == source_id), None)
    entry = (source or {}).get("trial_restart")
    if not entry:
        return None
    entry = entry if isinstance(entry, dict) else {}
    day, pr, why = entry.get("date"), str(entry.get("pr") or ""), str(entry.get("why") or "").strip()
    day = day.isoformat() if isinstance(day, _dt.date) else str(day or "")
    try:
        _dt.date.fromisoformat(day)
    except ValueError:
        day = ""
    if not day or not RESTART_PR.fullmatch(pr) or not why:
        raise ValueError(f"source {source_id}: trial_restart needs date (YYYY-MM-DD), pr (#<number>) and why")
    return {"marker": f"{day} {pr}", "why": why}


DAILY_DIFFS = {"enabled": bool, "page": str, "section": str, "file_date_format": str, "max_per_run": int,
               "overlap_days": int}


def daily_diffs(source_id: str, path=None):
    """A browser source's daily difference files (pipeline.daily_diffs), or None if it has none: whether they
    are on, the public page that lists them (on the source's own host), the section of that page to read,
    how the file's name gives its date, how many files one run takes, and how many days before the full
    file's date its diffs are applied again (docs/browser-downloads.md)."""
    data = yaml.safe_load(Path(_path(path)).read_text(encoding="utf-8"))
    source = next((s for s in data.get("sources", []) if s.get("id") == source_id), None)
    config = ((source or {}).get("pipeline") or {}).get("daily_diffs")
    if not config:
        return None
    for key, kind in DAILY_DIFFS.items():
        if not isinstance(config.get(key), kind) or (kind is int and isinstance(config.get(key), bool)):
            raise ValueError(f"source {source_id}: daily_diffs.{key} must be a {kind.__name__}")
    if not config["page"].startswith("https://"):
        raise ValueError(f"source {source_id}: daily_diffs.page must be an https address")
    if config["max_per_run"] < 1 or config["overlap_days"] < 0:
        raise ValueError(f"source {source_id}: daily_diffs needs max_per_run >= 1 and overlap_days >= 0")
    return {k: config[k] for k in DAILY_DIFFS}


def browser_fallbacks(path=None, egress_path=None, approved_only: bool = True) -> dict:
    """Sources with a browser fallback (pipeline.browser_fallback) whose every host the owner approved as
    a browser host for that source (config/egress-allowlist.yaml browser_hosts): {regular job: {source,
    store, page, link, hosts, job}}, ``job`` being the fallback's own job (<regular job>-browser).
    A fallback whose hosts aren't all approved is left out: it neither runs nor joins the cycle."""
    data = yaml.safe_load(Path(_path(path)).read_text(encoding="utf-8"))
    egress = Path(egress_path or os.environ.get("LC_EGRESS_CONFIG") or Path(_path(path)).parent / "egress-allowlist.yaml")
    approved = {}
    if egress.exists():
        for entry in (yaml.safe_load(egress.read_text(encoding="utf-8")) or {}).get("browser_hosts") or []:
            if isinstance(entry, dict) and entry.get("approved") and entry.get("host") and entry.get("source"):
                approved.setdefault(str(entry["source"]), set()).add(str(entry["host"]).lower())
    out = {}
    for source in data.get("sources", []):
        pipeline, fallback = source.get("pipeline") or {}, (source.get("pipeline") or {}).get("browser_fallback")
        if not fallback:
            continue
        page, hosts = str(fallback.get("page", "")), [str(h).lower() for h in fallback.get("hosts") or []]
        if not page.startswith("https://") or not hosts:
            raise ValueError(f"source {source['id']}: browser_fallback needs an https page and its hosts")
        if page.split("/")[2].lower() not in hosts:
            raise ValueError(f"source {source['id']}: the fallback page's host must be among its hosts")
        if not approved_only or set(hosts) <= approved.get(source["id"], set()):
            out[pipeline["job"]] = {"source": source["id"], "store": pipeline["store"], "page": page,
                                    "link": fallback.get("link"), "hosts": hosts, "job": f"{pipeline['job']}-browser"}
    return out
