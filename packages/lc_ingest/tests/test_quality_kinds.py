"""lc_ingest.quality KINDS lists every anomaly kind ``add`` counts: the check-in's tolerances
(config/cycle.yaml checkin.trials) name these exact strings."""

from datetime import date

from lc_ingest.quality import KINDS, Quality


def test_every_kind_counted_is_listed():
    q = Quality("x", today=date(2026, 12, 26))
    odd = [
        {"directoryId": "a", "legalName": "A", "legalAddress": {"country": "GB", "postalCode": "1"}},
        {"directoryId": "a", "legalName": "A", "legalAddress": {"country": "GB", "postalCode": "1"}},
        {"directoryId": "b", "legalName": "123 456"},
        {"directoryId": "c", "legalName": "X" * 251},
        {"directoryId": "d", "legalName": "Bad � name"},
        {"directoryId": "e", "legalName": "See www.example.org", "website": "mail me: a@b.org"},
        {"directoryId": "f", "legalName": "Dates One", "incorporationDate": "1999-02-30", "dissolutionDate": "soon"},
        {"directoryId": "g", "legalName": "Dates Two", "incorporationDate": "2999-01-01", "dissolutionDate": "1500-01-01"},
        {"directoryId": "h", "legalName": "Dates Three", "incorporationDate": "1400-01-01", "dissolutionDate": "2999-01-01"},
        {"directoryId": "i", "legalName": "Dates Four", "incorporationDate": "2020-01-01", "dissolutionDate": "2010-01-01"},
    ]
    for record in odd:
        q.add(record)
    counted = set(q.summary()["anomalies"])
    assert counted <= set(KINDS), counted - set(KINDS)
    assert counted == set(KINDS), set(KINDS) - counted  # every listed kind can actually be produced
