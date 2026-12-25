"""The instance-values guard (scripts/check_instance_values.py): the public code holds no instance values.

The instance-shaped strings below are built at run time, so this file never holds one itself.
"""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_instance_values as civ  # noqa: E402

AT = "@"
SA_DOMAIN = ".iam.gserviceaccount" + ".com"


def test_the_repository_has_no_instance_values():
    found = civ.scan(civ.ROOT)
    assert not found, "instance values in tracked files (use placeholders; see the script's docstring):\n" + "\n".join(
        str(f) for f in found)


def test_the_denylist_is_well_formed_and_holds_hashes_only():
    hashes = civ.load_denylist(civ.ROOT)
    assert hashes and all(len(h) == 64 for h in hashes)


def test_pending_files_say_why_and_exist():
    for path, why in civ.PENDING.items():
        assert why and (civ.ROOT / path).exists(), path


BAD = {
    "service-account": "lc-ingest" + AT + "acme-prod-1" + SA_DOMAIN,
    "project-number": "/projects/" + "5" + "60719" + "38214" + "/locations/x",
    "run-app": "https://site-" + "abc123-uc" + ".a.run" + ".app/",
    "bucket": "gs" + "://acme-prod-data/state.json",
}


@pytest.mark.parametrize("rule,text", BAD.items())
def test_each_rule_fires(rule, text):
    assert [f.rule for f in civ.scan_text("x.py", text, set())] == [rule]


GOOD = [
    "lc-ingest" + AT + "$PROJECT" + SA_DOMAIN,
    "lc-workflow" + AT + "${{ vars.GCP_PROJECT_ID }}" + SA_DOMAIN,
    "serviceAccount:service-${data.google_project.this.number}" + AT + "gcp-sa-iap" + SA_DOMAIN,
    "x" + AT + "gcp-sa-iap" + SA_DOMAIN,
    "lc-site" + AT + "example-project" + SA_DOMAIN,
    "/projects/123456789012/locations/us-central1/services/lei-commons-site",
    "/projects/000000000000/global/backendServices/1234567890123456789",
    "https://example-abc.a.run" + ".app/",
    "its run.app address",
    "gs" + "://${PROJECT}-control/state.json",
    "gs" + "://$DATA_BUCKET/x",
    "gs" + "://<project>-data/publish/",
    'f"gs' + '://{bucket}/{name}"',
    'uri.startswith("gs' + '://")',
    "gs" + "://example-project-control/state.json",
    "gs" + "://lc-data/intake/x",
]


@pytest.mark.parametrize("text", GOOD)
def test_placeholders_and_variables_pass(text):
    assert civ.scan_text("x.tf", text, set()) == []


def test_a_denylisted_value_is_found_inside_longer_names_and_any_case():
    denied = {civ.sha256("acme-prod"), civ.sha256("owner.example.net")}
    text = "\n".join([
        "bucket = 'ACME-PROD-snapshots'",           # inside a bucket name, upper case
        "see https://www.owner.example.net/admin",  # inside a host name
        "acme-production and acme-pro are fine",   # not the value itself
        "nothing here",
    ])
    assert [(f.line, f.rule) for f in civ.scan_text("x.md", text, denied)] == [(1, "denylisted"), (2, "denylisted")]


def test_the_scan_skips_pending_files_and_binaries_and_names_no_values(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / civ.DENYLIST).write_text(f"# a comment\n{civ.sha256('acme-prod')}  # the project\n")
    (tmp_path / "a.py").write_text("PROJECT = 'acme-prod'\n")
    (tmp_path / "later.py").write_text("PROJECT = 'acme-prod'\n")
    (tmp_path / "blob.bin").write_bytes(b"\0acme-prod")
    found = civ.scan(tmp_path, pending={"later.py": "another pull request"})
    assert [str(f) for f in found] == ["a.py:1: denylisted"]


def test_a_malformed_denylist_stops_the_check(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / civ.DENYLIST).write_text("acme-prod\n")
    with pytest.raises(ValueError, match="SHA-256"):
        civ.load_denylist(tmp_path)


def test_the_command_line(tmp_path, capsys):
    assert civ.main(["--hash", " ACME-Prod "]) == 0
    assert capsys.readouterr().out.strip() == civ.sha256("acme-prod")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "ok.py").write_text("PROJECT = 'example-project'\n")
    (tmp_path / "bad.tf").write_text('uri = "gs' + '://acme-prod-data/x"\n')
    subprocess.run(["git", "-C", str(tmp_path), "add", "ok.py", "bad.tf"], check=True)
    assert civ.main(["--root", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "bad.tf:1: bucket" in out and "acme-prod" not in out
