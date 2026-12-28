"""config/approvals.yaml: which changes need the owner's approval (lc_core.approval_rules)."""

import pytest
import yaml

from pathlib import Path

from lc_core.approval_rules import CYCLE, REGISTRY, load, promotion_only


def test_the_real_rules_load_and_cover_the_sensitive_parts():
    rules = load()
    assert rules.context == "owner-approval" and rules.app_name == "lei-commons-guardian"
    sensitive = [
        ".github/workflows/deploy-site.yml", "infra/terraform/site_lb.tf", "bootstrap/bootstrap.sh",
        "config/sources.yaml", "config/approvals.yaml", "constitution.md", "scripts/check_system_state.py",
        "services/conduct_proxy/conduct_proxy/upstream.py",
        "packages/lc_core/lc_core/totp.py", "packages/lc_core/lc_core/second_factor.py",
        "packages/lc_core/lc_core/approval_rules.py", "services/site/lc_site/server.py",
        "services/site/lc_site/approvals.py", "services/site/Dockerfile", "agents/harness/main.py",
    ]
    ordinary = [
        "services/site/lc_site/static/views/search.js", "packages/lc_publish/lc_publish/snapshot.py",
        "services/ingest_ny/ingest_ny/job.py", "docs/admin.md", "README.md", "packages/lc_core/lc_core/sources.py",
        "packages/lc_core/tests/test_totp.py", "scripts/render_cycle.py",
    ]
    assert rules.sensitive(sensitive) == sorted(sensitive)
    assert rules.sensitive(ordinary) == []


def test_patterns_respect_directories():
    rules = load()
    assert rules.sensitive(["docs/constitution.md", "x/.github/workflows/a.yml", "configs/x.yaml"]) == []


@pytest.mark.parametrize("change,error", [
    ({"context": ""}, "context"),
    ({"sensitive_paths": []}, "sensitive_paths"),
    ({"sensitive_paths": ["/absolute"]}, "sensitive_paths"),
    ({"github_app": {"name": "x", "app_id": 0, "installation_id": 1, "key_secret": "s"}}, "app_id"),
    ({"github_app": {"name": "x", "app_id": 1, "installation_id": "two", "key_secret": "s"}}, "installation_id"),
    ({"github_app": {"name": "", "app_id": 1, "installation_id": 2}}, "name"),
])
def test_a_bad_config_is_refused(tmp_path, change, error):
    good = {"context": "owner-approval", "owner_login": "o", "sensitive_paths": ["infra/**"],
            "github_app": {"name": "x", "app_id": 1, "installation_id": 2, "key_secret": "s"}}
    path = tmp_path / "approvals.yaml"
    path.write_text(yaml.safe_dump({**good, **change}))
    with pytest.raises(ValueError, match=error):
        load(path, env={})


# ---- the instance's own values come from the environment (the code is public) ----

def test_the_committed_config_holds_no_instance_values():
    data = yaml.safe_load((Path(__file__).resolve().parents[3] / "config" / "approvals.yaml").read_text())
    assert "owner_login" not in data and set(data["github_app"]) == {"name"}
    rules = load(env={})
    assert (rules.owner_login, rules.app_id, rules.installation_id) == ("", None, None)
    assert rules.key_secret == "github-app-lei-commons-guardian"  # the key's usual secret (bootstrap/github-apps.sh)


def test_the_environment_gives_the_instance_values():
    rules = load(env={"OWNER_LOGIN": " the-owner ", "LC_GUARDIAN_APP_ID": "1234567",
                      "LC_GUARDIAN_INSTALLATION_ID": "12345678", "LC_GUARDIAN_KEY_SECRET": "elsewhere"})
    assert (rules.owner_login, rules.app_id, rules.installation_id, rules.key_secret) == (
        "the-owner", 1234567, 12345678, "elsewhere")


def test_the_environment_wins_over_a_private_overlay(tmp_path):
    path = tmp_path / "approvals.yaml"
    path.write_text(yaml.safe_dump({"context": "c", "owner_login": "file-owner", "sensitive_paths": ["infra/**"],
                                    "github_app": {"name": "x", "app_id": 5, "installation_id": 6}}))
    assert (load(path, env={}).owner_login, load(path, env={}).app_id) == ("file-owner", 5)
    rules = load(path, env={"OWNER_LOGIN": "env-owner", "LC_GUARDIAN_APP_ID": "7"})
    assert (rules.owner_login, rules.app_id, rules.installation_id) == ("env-owner", 7, 6)
    with pytest.raises(ValueError, match="LC_GUARDIAN_APP_ID"):
        load(path, env={"LC_GUARDIAN_APP_ID": "-3"})


def test_the_guard_is_itself_sensitive():
    assert load(env={}).sensitive(["scripts/check_instance_values.py", "scripts/instance_denylist.sha256"]) == [
        "scripts/check_instance_values.py", "scripts/instance_denylist.sha256"]


# ---- promotion of trial sources: no approval needed (owner decision 2026-11-22) ----

ROOT = Path(__file__).resolve().parents[3]
REAL_REGISTRY = (ROOT / REGISTRY).read_text(encoding="utf-8")
REAL_CYCLE = (ROOT / CYCLE).read_text(encoding="utf-8")


def _render_cycle(registry_text):
    """The cycle the repo's renderer makes from this registry (scripts/render_cycle.py, as committed)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("render_cycle", ROOT / "scripts" / "render_cycle.py")
    render_cycle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(render_cycle)
    return render_cycle.text(yaml.safe_load(registry_text), yaml.safe_load(render_cycle.CONFIG.read_text()))


def _with_a_trial():
    """(registry, cycle) with a source on trial: the real ones if a source is on trial now; otherwise the real
    registry with its last production source put back on trial, and the cycle rendered from it (every trial may
    have been promoted, 2026-12-12)."""
    data = yaml.safe_load(REAL_REGISTRY)
    if any((s.get("pipeline") or {}).get("stage") == "trial" for s in data["sources"]):
        return REAL_REGISTRY, REAL_CYCLE
    last = [s for s in data["sources"] if (s.get("pipeline") or {}).get("stage") == "production"][-1]
    last["pipeline"]["stage"] = "trial"
    registry = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    return registry, _render_cycle(registry)


REAL_REGISTRY, REAL_CYCLE = _with_a_trial()


def _a_trial(registry_text):
    data = yaml.safe_load(registry_text)
    return next(s for s in data["sources"] if (s.get("pipeline") or {}).get("stage") == "trial")


def _promote(source_id, registry_text=REAL_REGISTRY):
    data = yaml.safe_load(registry_text)
    for s in data["sources"]:
        if s["id"] == source_id:
            s["pipeline"]["stage"] = "production"
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


def _cycle_moving(job, cycle_text=REAL_CYCLE):
    data = yaml.safe_load(cycle_text)
    for step in data["main"]["steps"]:
        if "init" in step:
            for item in step["init"]["assign"]:
                if "sources" in item:
                    item["sources"].append(job)
        if "trials" in step:
            step["trials"]["parallel"]["for"]["in"].remove(job)
    data["main"]["steps"] = [s for s in data["main"]["steps"] if not ("trials" in s and not s["trials"]["parallel"]["for"]["in"])]
    return yaml.safe_dump(data, sort_keys=False)


def test_a_pure_promotion_needs_no_approval():
    trial = _a_trial(REAL_REGISTRY)
    base = {REGISTRY: REAL_REGISTRY, CYCLE: REAL_CYCLE}
    head = {REGISTRY: _promote(trial["id"]), CYCLE: _cycle_moving(trial["pipeline"]["job"])}
    changed = [REGISTRY, CYCLE, "services/ingest_bulk/tests/test_x.py", "docs/source-trials.md"]
    assert promotion_only(changed, base, head) == [trial["id"]]
    assert promotion_only([REGISTRY], base, {**head, CYCLE: REAL_CYCLE}) == [trial["id"]]  # cycle left alone


def test_anything_more_than_a_promotion_needs_the_owner():
    trial = _a_trial(REAL_REGISTRY)
    job = trial["pipeline"]["job"]
    base = {REGISTRY: REAL_REGISTRY, CYCLE: REAL_CYCLE}
    head = {REGISTRY: _promote(trial["id"]), CYCLE: _cycle_moving(job)}
    for extra in ("scripts/render_cycle.py", "packages/lc_ingest/lc_ingest/bulk.py", "config/egress-allowlist.yaml",
                  "infra/terraform/cycle.tf", "docs/tool.py"):
        assert promotion_only([REGISTRY, CYCLE, extra], base, head) is None, extra
    data = yaml.safe_load(head[REGISTRY])  # another field of the registry changed too
    next(s for s in data["sources"] if s["id"] == trial["id"])["pipeline"]["job"] = "something-else"
    assert promotion_only([REGISTRY, CYCLE], base, {**head, REGISTRY: yaml.safe_dump(data)}) is None
    demoted = yaml.safe_load(REAL_REGISTRY)  # production to trial is not a promotion
    prod = next(s for s in demoted["sources"] if (s.get("pipeline") or {}).get("stage") == "production")
    prod["pipeline"]["stage"] = "trial"
    assert promotion_only([REGISTRY], base, {REGISTRY: yaml.safe_dump(demoted), CYCLE: REAL_CYCLE}) is None
    assert promotion_only([REGISTRY], base, base) is None  # nothing promoted
    cycle = yaml.safe_load(head[CYCLE])  # the cycle changed beyond moving the job
    cycle["main"]["steps"].append({"extra": {"call": "sys.log"}})
    assert promotion_only([REGISTRY, CYCLE], base, {**head, CYCLE: yaml.safe_dump(cycle)}) is None
    kept = yaml.safe_load(REAL_CYCLE)  # the job still in the trials step
    for step in kept["main"]["steps"]:
        if "init" in step:
            for item in step["init"]["assign"]:
                if "sources" in item:
                    item["sources"].append(job)
    assert promotion_only([REGISTRY, CYCLE], base, {**head, CYCLE: yaml.safe_dump(kept)}) is None
    assert promotion_only([REGISTRY, CYCLE], base, {**head, REGISTRY: "not: [yaml"}) is None
