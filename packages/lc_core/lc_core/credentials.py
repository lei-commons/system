"""Credentials the owner enters for a source, kept in Secret Manager, never in a repository (owner decision
2026-12-24; constitution Article 2.2: "a credential the owner entered and approved for that specific source and
method on the admin page").

A source that needs one declares it in config/sources.yaml:

    credential: {kind: sftp-login, fields: [username, password]}

From that one line:
- Terraform (infra/terraform/credentials.tf) creates an empty secret ``source-credential-<id>``, which the site may
  add versions to and see the metadata of (never read), and the conduct gateway may read;
- the admin page's Data sources tab shows a "Set credential" form for the source (owner action
  ``credential-set:<id>``, lc_core.owner): IAP re-authentication and a fresh code, as every owner action;
- the decision log records who set it, when and the secret version, never the values;
- the page shows only whether it is set, since when, and the last login's result, never the values.

Kinds: ``sftp-login`` (username, password), for sources that publish bulk files over SFTP with a login they give
everyone (the gateway logs in itself; conduct_proxy.sftp), and ``api-key`` (key), for a registry API that needs a
key, so future sources reuse the same path.
"""

from __future__ import annotations

import json
import re

KINDS = {"sftp-login": ("username", "password"), "api-key": ("key",)}
SECRET_PREFIX = "source-credential-"
MAX_VALUE = 512
SOURCE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# What the job writes beside its store after each run, for the admin page: the last login's result, never a value.
STATUS_NAME = "credential.json"
LOGIN_RESULTS = ("ok", "refused", "missing")


class Invalid(Exception):
    """A credential declaration or a submitted credential that can't be used. Messages never quote a value."""


def secret_id(source: str) -> str:
    if not isinstance(source, str) or not SOURCE_ID.fullmatch(source):
        raise Invalid("not a source id")
    return SECRET_PREFIX + source


def declaration(source: dict) -> dict | None:
    """The source's credential declaration, checked: {kind, fields}, or None if it declares none."""
    spec = source.get("credential")
    if spec is None:
        return None
    if not isinstance(spec, dict) or spec.get("kind") not in KINDS:
        raise Invalid(f"{source.get('id')}: credential.kind must be one of {', '.join(KINDS)}")
    fields = tuple(spec.get("fields") or KINDS[spec["kind"]])
    if fields != KINDS[spec["kind"]]:
        raise Invalid(f"{source.get('id')}: a {spec['kind']} credential has the fields {', '.join(KINDS[spec['kind']])}")
    secret_id(source.get("id"))
    return {"kind": spec["kind"], "fields": list(fields)}


def declared(registry: list) -> dict:
    """{source id: declaration} for every source in the registry that needs a credential."""
    return {s["id"]: d for s in registry if (d := declaration(s)) is not None}


def validate(spec: dict, values) -> dict:
    """The submitted values, checked against the declaration: exactly its fields, each a non-empty line of text."""
    if not isinstance(values, dict):
        raise Invalid("the credential must be given as its fields")
    fields = spec["fields"]
    extra = sorted(set(values) - set(fields))
    if extra:
        raise Invalid(f"unexpected field(s): {', '.join(extra)}")
    out = {}
    for name in fields:
        value = values.get(name)
        if not isinstance(value, str) or not value.strip():
            raise Invalid(f"{name} is missing")
        if len(value) > MAX_VALUE or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
            raise Invalid(f"{name} must be one line of at most {MAX_VALUE} characters")
        out[name] = value.strip() if name != "password" and name != "key" else value
    return out


def encode(values: dict) -> bytes:
    return json.dumps(values, sort_keys=True).encode("utf-8")


def decode(data: bytes, spec_fields=None) -> dict:
    values = json.loads(data.decode("utf-8"))
    if not isinstance(values, dict) or (spec_fields and any(not isinstance(values.get(f), str) for f in spec_fields)):
        raise Invalid("the stored credential isn't in the expected form")
    return values


class SecretStore:
    """Per-source credentials in Secret Manager. The site adds versions and reads metadata; the gateway reads values."""

    def __init__(self, project: str, client=None):
        if client is None:
            from google.cloud import secretmanager

            client = secretmanager.SecretManagerServiceClient()
        self._client, self._project = client, project

    def _name(self, source: str) -> str:
        return f"projects/{self._project}/secrets/{secret_id(source)}"

    def add(self, source: str, values: dict) -> str:
        """Store a new version; returns its version number. The previous versions stay (Secret Manager's history)."""
        response = self._client.add_secret_version(parent=self._name(source), payload={"data": encode(values)})
        return response.name.rsplit("/", 1)[-1]

    def status(self, source: str) -> dict:
        """{set, setOn, version}: metadata only, the newest enabled version. Never reads a value."""
        versions = list(self._client.list_secret_versions(request={"parent": self._name(source), "filter": "state:ENABLED"}))
        if not versions:
            return {"set": False, "version": None, "setOn": None}
        newest = max(versions, key=lambda v: int(v.name.rsplit("/", 1)[-1]))
        created = getattr(newest, "create_time", None)
        return {"set": True, "version": newest.name.rsplit("/", 1)[-1],
                "setOn": created.isoformat() if hasattr(created, "isoformat") else (str(created) if created else None)}

    def read(self, source: str) -> dict | None:
        """The latest value, or None if none is set (no version, or every version disabled)."""
        from google.api_core.exceptions import FailedPrecondition, NotFound

        try:
            response = self._client.access_secret_version(name=f"{self._name(source)}/versions/latest")
        except (NotFound, FailedPrecondition):
            return None
        return decode(response.payload.data)
