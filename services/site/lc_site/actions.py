"""Owner actions taken inline on the site's pages (Data sources, System).

POST /api/v1/admin/act with a JSON body {action, reason, code}, plus ``fields`` (a source's
attributes) or ``hint`` (a suggestion for Claude) for changes to the registry, or ``credential``
(a source's login or key; lc_core.credentials: stored in Secret Manager only, never logged). Accepted only when:
- the request carries the owner's IAP login (checked by the server first);
- the browser marks it same-origin (Sec-Fetch-Site), with a JSON body, so no
  other site and no plain HTML form can send it;
- the reason is given (optional for registry changes) and the authenticator code is
  fresh: a code works once (lc_core.totp).
The work itself is lc_core.owner.perform.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from lc_core.owner import Outcome, perform
from lc_core.second_factor import active

MAX_BODY = 32768  # a 1,000-character suggestion or summary, even all escaped, fits


class OwnerActions:
    def __init__(self, *, backend, verifier, read_secret, sources, registry, clock=None, log=None, on_change=None):
        self.backend, self.verifier, self._read_secret = backend, verifier, read_secret
        self.sources, self.registry = sources, registry
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.log = log or (lambda record: print(json.dumps(record, sort_keys=True), flush=True))
        self.on_change = on_change or (lambda: None)

    def secret(self):
        """The active key (lc_core.second_factor): none while it's being set up; the current one during a rotation."""
        return active(self._read_secret())

    def handle(self, email: str, headers, body: bytes) -> Outcome:
        if headers.get("Sec-Fetch-Site") != "same-origin":
            return Outcome(403, "Actions must come from this site's own pages.")
        if not (headers.get("Content-Type") or "").startswith("application/json"):
            return Outcome(415, "Send the action as JSON.")
        if not body or len(body) > MAX_BODY:
            return Outcome(400, "The request is empty or too big.")
        try:
            data = json.loads(body)
            action, reason, code = str(data.get("action", "")), str(data.get("reason", "")), str(data.get("code", ""))
            extra = {k: data[k] for k in ("fields", "hint", "credential") if k in data}
        except (ValueError, AttributeError, TypeError):
            return Outcome(400, "The request isn't valid JSON.")
        try:
            secret = self.secret()
        except Exception as exc:
            self.log({"event": "secret-unavailable", "error": type(exc).__name__})
            return Outcome(503, "The second factor can't be checked right now, so nothing was done.")
        outcome = perform(backend=self.backend, verifier=self.verifier, secret=secret, sources=self.sources,
                          registry=self.registry, action=action, reason=reason, code=code, email=email,
                          now=self.clock().strftime("%Y-%m-%dT%H:%M:%SZ"), trigger="site", log=self.log, data=extra)
        self.log({"event": "owner-action", "action": action, "status": outcome.status})
        if outcome.ok:
            self.on_change()
        return outcome
