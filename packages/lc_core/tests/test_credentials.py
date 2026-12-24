"""Owner-entered source credentials (owner decision 2026-12-24): the declaration, the checks, the Secret Manager store
and the owner action ``credential-set:<source>``. Every value here is made up."""

import json
from types import SimpleNamespace

import pytest

from lc_core import credentials
from lc_core.actions import known
from lc_core.approvals import registry
from lc_core.owner import perform
from lc_core.totp import MemorySteps, Verifier, code_at

SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
FAKE = {"username": "fake-user", "password": "fake-pass-not-real"}
REGISTRY = [{"id": "us-fl-dos", "name": "Florida", "credential": {"kind": "sftp-login", "fields": ["username", "password"]}},
            {"id": "gleif", "name": "GLEIF"}]


# ---- the declaration and the checks ----

def test_the_real_registry_declares_florida_and_nothing_else_is_malformed():
    needs = credentials.declared(registry())
    assert needs["us-fl-dos"] == {"kind": "sftp-login", "fields": ["username", "password"]}


@pytest.mark.parametrize("spec", [{"kind": "ftp"}, {"kind": "sftp-login", "fields": ["password"]}, "sftp-login"])
def test_a_malformed_declaration_is_refused(spec):
    with pytest.raises(credentials.Invalid):
        credentials.declaration({"id": "x", "credential": spec})


def test_the_fields_default_from_the_kind():
    assert credentials.declaration({"id": "x", "credential": {"kind": "api-key"}}) == {"kind": "api-key", "fields": ["key"]}
    assert credentials.declaration({"id": "x"}) is None


@pytest.mark.parametrize("values, message", [
    ({"username": "u"}, "password is missing"),
    ({"username": "u", "password": "  "}, "password is missing"),
    ({"username": "u", "password": "p", "host": "h"}, "unexpected field"),
    ({"username": "u", "password": "p\nq"}, "one line"),
    ({"username": "u", "password": "p" * 600}, "one line"),
    ("u:p", "given as its fields"),
])
def test_submitted_values_are_checked_and_never_quoted(values, message):
    with pytest.raises(credentials.Invalid, match=message) as exc:
        credentials.validate({"kind": "sftp-login", "fields": ["username", "password"]}, values)
    assert "p\nq" not in str(exc.value) and "ppp" not in str(exc.value)


def test_a_secret_value_is_kept_exactly():
    out = credentials.validate({"kind": "sftp-login", "fields": ["username", "password"]},
                               {"username": " fake-user ", "password": " spaced! "})
    assert out == {"username": "fake-user", "password": " spaced! "}


def test_secret_names():
    assert credentials.secret_id("us-fl-dos") == "source-credential-us-fl-dos"
    with pytest.raises(credentials.Invalid):
        credentials.secret_id("../x")


# ---- the store ----

class FakeClient:
    def __init__(self):
        self.versions, self.added = [], []

    def add_secret_version(self, parent, payload):
        self.added.append((parent, payload["data"]))
        n = len(self.added)
        self.versions.append(SimpleNamespace(name=f"{parent}/versions/{n}", create_time=f"2026-12-24T10:0{n}:00Z"))
        return SimpleNamespace(name=f"{parent}/versions/{n}")

    def list_secret_versions(self, request):
        assert request["filter"] == "state:ENABLED"
        return list(self.versions)

    def access_secret_version(self, name):
        from google.api_core.exceptions import NotFound

        if not self.added:
            raise NotFound("no versions")
        return SimpleNamespace(payload=SimpleNamespace(data=self.added[-1][1]))


def test_the_store_adds_versions_and_reports_metadata_only():
    client = FakeClient()
    store = credentials.SecretStore("p", client=client)
    assert store.status("us-fl-dos") == {"set": False, "version": None, "setOn": None}
    assert store.read("us-fl-dos") is None
    assert store.add("us-fl-dos", FAKE) == "1"
    assert store.add("us-fl-dos", FAKE) == "2"
    assert client.added[0][0] == "projects/p/secrets/source-credential-us-fl-dos"
    status = store.status("us-fl-dos")
    assert status["set"] and status["version"] == "2" and FAKE["password"] not in json.dumps(status)
    assert store.read("us-fl-dos") == FAKE


# ---- the owner action ----

class Backend:
    def __init__(self, fail=None):
        self.events, self.stored, self.fail = [], [], fail

    def add_credential(self, source, values):
        if self.fail:
            raise self.fail
        self.stored.append((source, values))
        return str(len(self.stored))

    def record(self, event):
        self.events.append(event)


class Clock:
    t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def act():
    clock, backend = Clock(), Backend()
    verifier = Verifier(MemorySteps(), clock=clock)
    logs = []

    def run(action, credential=None, code=None, reason=""):
        code = code if code is not None else code_at(SECRET, int(clock.t) // 30)
        data = {} if credential is None else {"credential": credential}
        return perform(backend=backend, verifier=verifier, secret=SECRET, sources=[], registry=REGISTRY, action=action,
                       reason=reason, code=code, email="o@x.test", now="2026-12-24T10:00:00Z", trigger="site",
                       log=logs.append, data=data)

    run.backend, run.logs, run.clock = backend, logs, clock
    return run


def test_only_a_source_that_declares_a_credential_offers_the_action():
    assert known([], "credential-set:us-fl-dos", REGISTRY)
    assert not known([], "credential-set:gleif", REGISTRY)
    assert not known([], "credential-set:nowhere", REGISTRY)


def test_setting_a_credential_stores_it_and_logs_who_when_and_the_version_never_the_values(act):
    out = act("credential-set:us-fl-dos", dict(FAKE), reason="as published on the download page")
    assert out.ok and "version 1" in out.message
    assert act.backend.stored == [("us-fl-dos", FAKE)]
    event = act.backend.events[-1]
    assert event["decision"] == "done" and event["actor"] == "owner:o@x.test" and event["ts"] == "2026-12-24T10:00:00Z"
    assert event["subject"] == "source us-fl-dos" and event["change"] == "credential" and event["version"] == "1"
    assert event["fields"] == "username, password" and event["kind"] == "sftp-login"
    text = json.dumps(act.backend.events) + json.dumps(act.logs) + out.message
    assert FAKE["password"] not in text and FAKE["username"] not in text


def test_a_bad_form_answers_400_and_leaves_the_code_unused(act):
    code = code_at(SECRET, int(act.clock.t) // 30)
    assert act("credential-set:us-fl-dos", {"username": "u"}, code=code).status == 400
    assert act.backend.stored == []
    assert act("credential-set:us-fl-dos", dict(FAKE), code=code).ok  # the same code still works


def test_a_wrong_code_stores_nothing(act):
    out = act("credential-set:us-fl-dos", dict(FAKE), code="000000")
    assert out.status == 403 and act.backend.stored == []
    assert act.backend.events[-1]["decision"] == "rejected"


def test_an_undeclared_source_is_not_an_action(act):
    assert act("credential-set:gleif", dict(FAKE)).status == 404


def test_a_missing_secret_says_the_bootstrap_creates_it_and_never_quotes_values(act):
    class NotFound(Exception):
        pass

    act.backend.fail = NotFound(f"secret not found; payload {FAKE['password']}")
    out = act("credential-set:us-fl-dos", dict(FAKE))
    assert out.status == 503 and "bootstrap" in out.message
    text = json.dumps(act.backend.events) + json.dumps(act.logs) + out.message
    assert FAKE["password"] not in text
    assert act.backend.events[-1]["decision"] == "failed"
