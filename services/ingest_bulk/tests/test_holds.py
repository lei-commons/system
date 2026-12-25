"""A held source's one try a day (lc_core.issues): still down ends cleanly; anything else is reported as usual."""

from lc_core.decisions import failure
from lc_core.fetch import FetchError

from ingest_bulk import job

HOLD = {"since": "2026-12-24", "key": "source:au-asic:FetchError-503"}


def test_still_down_ends_cleanly_with_an_automatic_unavailable():
    seen = []
    assert job.still_down("au-asic", HOLD, failure(FetchError("https://data.gov.au/x answered 503", status=503)), "source",
                          log=seen.append)
    assert seen == [{"event": "source-unavailable", "source": "au-asic", "auto": True, "since": "2026-12-24",
                     "error": "FetchError", "status": 503,
                     "why": "held automatically since 2026-12-24: still down on today's one try"}]


def test_a_gateway_timeout_on_a_held_trial_is_still_down():
    seen = []
    assert job.still_down("pl-krs", HOLD, {"error": "Denied", "event": "denied", "rule": "upstream-error"}, "trial",
                          log=seen.append)
    assert seen[0]["rule"] == "upstream-error"


def test_other_failures_and_unheld_sources_are_reported_as_usual():
    seen = []
    assert not job.still_down("au-asic", HOLD, failure(ValueError("a new column")), "source", log=seen.append)
    assert not job.still_down("au-asic", None, failure(FetchError("down", status=503)), "source", log=seen.append)
    assert seen == []
