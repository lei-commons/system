"""The instance's domain and project for the DeDi tests: placeholders, as Terraform would set the real ones."""

import pytest


@pytest.fixture(autouse=True)
def instance_settings(monkeypatch):
    monkeypatch.setenv("LC_SITE_DOMAIN", "directory.example.org")
    monkeypatch.setenv("GCP_PROJECT_ID", "example-project")
