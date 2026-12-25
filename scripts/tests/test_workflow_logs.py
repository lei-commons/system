"""This repository's workflow logs are public, so they don't show the instance (docs repository,
04-designs/instance-separation.md, step 2): instance values are organisation secrets, which GitHub hides; derived
values are masked; gcloud and docker print only on failure."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
CLOUD_FLOWS = [f for f in FLOWS if "google-github-actions/auth" in f.read_text()]
QUIETLY = ROOT / "scripts" / "quietly.sh"
MASK = ROOT / "scripts" / "mask_instance_values.sh"

# Not instance values: a switch.
ALLOWED_VARS = {"STATE_CHECK_ENFORCED"}
SECRETS = {"GCP_PROJECT_ID", "GCP_REGION", "GCP_WIF_PROVIDER", "GCP_DEPLOYER_SA", "OWNER_LOGIN"}


def test_instance_values_are_secrets_not_variables():
    for f in FLOWS:
        text = f.read_text()
        used = set(re.findall(r"\bvars\.(\w+)", text))
        assert used <= ALLOWED_VARS, f"{f.name} reads {sorted(used - ALLOWED_VARS)} as variables (their logs show them)"
        for name in re.findall(r"\bsecrets\.(\w+)", text):
            assert name in SECRETS | {"GITHUB_TOKEN"}, f"{f.name}: unexpected secret {name}"


def test_every_cloud_workflow_masks_derived_values_before_signing_in():
    assert CLOUD_FLOWS
    for f in CLOUD_FLOWS:
        text = f.read_text()
        mask = text.find("run: bash scripts/mask_instance_values.sh")
        assert mask != -1, f"{f.name} doesn't mask the derived values"
        assert mask < text.find("google-github-actions/auth"), f"{f.name} masks after signing in"
        assert "GCP_WIF_PROVIDER: ${{ secrets.GCP_WIF_PROVIDER }}" in text[:mask]
        assert "CLOUDSDK_CORE_VERBOSITY: error" in text, f"{f.name}: gcloud isn't quiet"


def test_gcloud_and_docker_changes_print_only_on_failure():
    loud = re.compile(r"(?:^|run: |\$\(|if |then )\s*(?:gcloud (?:auth configure-docker|run (?:services|jobs) "
                      r"(?:update|deploy|execute|delete)|scheduler jobs (?:\"\$VERB\"|create|update|delete)|"
                      r"workflows (?:deploy|delete|run))|docker (?:build|push))\b", re.M)
    for f in CLOUD_FLOWS:
        for number, line in enumerate(f.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            assert not loud.search(line.strip()), f"{f.name}:{number} prints gcloud or docker output"
        # A service's address read into a variable is masked at once.
        text = f.read_text()
        for m in re.finditer(r"^(\s*)(\w+)=\"\$\(gcloud run services describe [^\n]*value\(status\.url\)[^\n]*\n", text, re.M):
            following = text[m.end():].splitlines()[0].strip()
            assert following == f'echo "::add-mask::${m.group(2)}"', f"{f.name}: ${m.group(2)} isn't masked"


def run(*args, env=None):
    return subprocess.run(["bash", *map(str, args)], capture_output=True, text=True, env=env)


def test_quietly_is_silent_on_success_and_shows_the_failure():
    ok = run(QUIETLY, "bash", "-c", "echo https://svc.example; echo revision-1 >&2")
    assert ok.returncode == 0 and ok.stdout == "" and ok.stderr == ""
    bad = run(QUIETLY, "bash", "-c", "echo step one; echo 'ERROR: denied' >&2; exit 3")
    assert bad.returncode == 3 and bad.stdout == ""
    assert "ERROR: denied" in bad.stderr and "step one" in bad.stderr and "exit 3" in bad.stderr


def test_quietly_can_keep_stdout_for_capture():
    ok = run(QUIETLY, "--stdout", "bash", "-c", "echo the-name; echo waiting >&2")
    assert ok.returncode == 0 and ok.stdout == "the-name\n" and ok.stderr == ""
    bad = run(QUIETLY, "--stdout", "bash", "-c", "echo partial; echo 'ERROR: x' >&2; exit 1")
    assert bad.returncode == 1 and bad.stdout == "partial\n" and "ERROR: x" in bad.stderr
    assert run(QUIETLY).returncode == 2


def test_the_mask_script_masks_the_project_number_and_the_image_without_printing_them_otherwise():
    env = {"PATH": "/usr/bin:/bin", "GCP_WIF_PROVIDER": "projects/123456789012/locations/global/workloadIdentityPools/p/providers/x",
           "IMAGE": "region-1-docker.pkg.dev/example-project/lei-commons/site", "REGION": "region-1"}
    out = run(MASK, env=env)
    assert out.returncode == 0
    lines = out.stdout.splitlines()
    assert lines == ["::add-mask::123456789012", "::add-mask::" + env["IMAGE"], "::add-mask::region-1-docker.pkg.dev"]
    missing = run(MASK, env={"PATH": "/usr/bin:/bin"})
    assert missing.returncode == 0 and missing.stdout.startswith("::warning::") and "add-mask" not in missing.stdout
