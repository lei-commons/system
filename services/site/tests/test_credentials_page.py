"""The Data sources page and the owner's credential for a source (owner decision 2026-12-24): only whether it is set,
since when and the last login's result reach the page, never a value; the form's values reach only the action."""

import json

from lc_site.actions import OwnerActions
from lc_site.system import SystemView

from test_system import Reader

FAKE = {"username": "fake-user", "password": "fake-pass-not-real"}


class CredentialReader(Reader):
    def __init__(self, status=None, login=None, broken=False):
        super().__init__()
        self.status, self.login, self.broken, self.asked = status, login, broken, []

    def credential_status(self, source):
        self.asked.append(source)
        if self.broken:
            raise PermissionError("no")
        return self.status or {"set": False, "version": None, "setOn": None}

    def bucket_json(self, bucket, name):
        if name == "trials/us-fl-dos/credential.json":
            return self.login
        return super().bucket_json(bucket, name)


def florida(page):
    return next(s for s in page["sources"] if s["id"] == "us-fl-dos")


def test_a_source_that_declares_a_credential_shows_its_state_and_last_login():
    reader = CredentialReader({"set": True, "version": "2", "setOn": "2026-12-24T10:00:00Z"},
                              {"lastLogin": {"result": "ok", "at": "2026-12-25T03:10:00Z"}})
    page = SystemView(reader).sources_page()
    c = florida(page)["credential"]
    assert c == {"kind": "sftp-login", "fields": ["username", "password"], "set": True, "version": "2",
                 "setOn": "2026-12-24T10:00:00Z", "error": None, "lastLogin": {"result": "ok", "at": "2026-12-25T03:10:00Z"}}
    assert reader.asked == ["us-fl-dos"]  # asked only for sources that declare one
    assert all(s["credential"] is None for s in page["sources"] if s["id"] != "us-fl-dos")


def test_not_set_and_unreadable_states():
    assert florida(SystemView(CredentialReader()).sources_page())["credential"]["set"] is False
    broken = florida(SystemView(CredentialReader(broken=True)).sources_page())["credential"]
    assert broken["set"] is None and broken["error"] == "PermissionError"


class Backend:
    def __init__(self):
        self.stored, self.events = [], []

    def add_credential(self, source, values):
        self.stored.append((source, values))
        return "1"

    def record(self, event):
        self.events.append(event)


class Verifier:
    def verify(self, secret, code):
        return code == "123456"

    def locked(self):
        return False


def test_the_form_posts_the_credential_to_the_action_and_the_site_log_never_has_it():
    backend, logs = Backend(), []
    registry = [{"id": "us-fl-dos", "name": "Florida", "credential": {"kind": "sftp-login", "fields": ["username", "password"]}}]
    actions = OwnerActions(backend=backend, verifier=Verifier(), read_secret=lambda: "JBSWY3DPEHPK3PXP", sources=[],
                           registry=registry, log=logs.append)
    actions.secret = lambda: "JBSWY3DPEHPK3PXP"
    body = json.dumps({"action": "credential-set:us-fl-dos", "reason": "", "code": "123456", "credential": FAKE}).encode()
    out = actions.handle("o@x.test", {"Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}, body)
    assert out.ok and backend.stored == [("us-fl-dos", FAKE)]
    text = json.dumps(logs) + json.dumps(backend.events) + out.message
    assert FAKE["password"] not in text and FAKE["username"] not in text
