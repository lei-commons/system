"""The run's deadline, for every request and every retry wait, not only for new records.

Before this, a run stopped taking new records at run.minutes, but records already in flight went on: each request
could wait through the gateway's retries and a hung connection could wait for the client's timeout, so a few
rate-limited records outlasted the job's own timeout and the run was killed before it saved (lei-commons/status#6).

Now the job's gateway is wrapped: once the deadline has passed no new request is sent, and a retry wait that would
end past the deadline isn't waited. Either raises PastDeadline; the record stays pending for the next run, and the
run saves its progress and ends inside its timeout.
"""

from __future__ import annotations

import time


class PastDeadline(Exception):
    """The run's deadline has passed: the record stays pending for the next run."""


class Deadline:
    """A deadline on ``clock`` (unset: no limit). ``sleep`` is given to the gateway for its retry waits."""

    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self.at = None
        self._clock, self._sleep = clock, sleep

    def set(self, at: float) -> None:
        self.at = at

    def check(self) -> None:
        if self.at is not None and self._clock() >= self.at:
            raise PastDeadline("the run's deadline has passed")

    def sleep(self, seconds: float) -> None:
        """Wait, unless the wait would end at or past the deadline."""
        if self.at is not None and self._clock() + seconds >= self.at:
            raise PastDeadline("a retry wait would end past the run's deadline")
        self._sleep(seconds)


class DeadlineGateway:
    """The job's gateway: sends no request once the deadline has passed. Build the wrapped gateway with
    ``sleep=deadline.sleep`` so its retry waits respect the deadline too."""

    def __init__(self, gateway, deadline: Deadline):
        self.gateway, self.deadline = gateway, deadline

    def open(self, target: str, method: str = "GET", headers: dict = None):
        self.deadline.check()
        return self.gateway.open(target, method=method, headers=headers)
