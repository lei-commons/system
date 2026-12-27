"""Registration-number shapes and declared number schemes in a trial's quality report (lc_ingest.quality)."""

from datetime import date

from lc_ingest.quality import Quality, _shape

TODAY = date(2026, 12, 27)


def record(i: int, number: str) -> dict:
    return {"directoryId": f"LE{i}", "legalName": f"COMPANY {i} SA", "registrationNumber": number,
            "legalAddress": {"country": "CO"}}


def measure(numbers, schemes=None) -> dict:
    q = Quality("x", today=TODAY, schemes=schemes)
    for i, number in enumerate(numbers):
        q.add(record(i, number))
    return q.summary()


def test_shapes_map_every_alphabets_letters():
    assert _shape("12-3456") == "99-9999"
    assert _shape("Fürth HRB 1234") == "AAAAA AAA 9999"
    assert _shape("Köln (Ehrenfeld) VR 1 ß") == "AAAA (AAAAAAAAA) AA 9 A"
    assert _shape("Berlin (Charlottenburg) HRB 12345 B") == "AAAAAA (AAAAAAAAAAAAAA) "  # cut to 24 characters


def test_declared_schemes_are_counted_with_the_numbers_matching_none():
    schemes = {"NIT": r"[89]\d{8}", "chamber-matrícula": r"\d{1,2}-[1-9]\d{0,9}"}
    out = measure(["890903938", "900123456", "04-111", "21-1234567", "12345", ""], schemes)
    assert out["numberSchemes"] == {"NIT": 2, "chamber-matrícula": 2, "(none)": 1}  # an empty number isn't counted
    assert out["schemeShare"] == 80.0
    assert out["mainShapeShare"] == 40.0  # unchanged: the main shape's share, schemes or not
    # a full match only: a NIT with something after it matches no scheme
    assert measure(["8909039381"], schemes)["numberSchemes"]["(none)"] == 1


def test_a_number_matching_two_schemes_counts_once_under_the_first():
    out = measure(["123"], {"digits": r"\d+", "three": r"\d{3}"})
    assert out["numberSchemes"] == {"digits": 1, "three": 0, "(none)": 0} and out["schemeShare"] == 100.0


def test_without_declared_schemes_the_report_is_as_before():
    out = measure(["890903938", "04-111"])
    assert "numberSchemes" not in out and "schemeShare" not in out
    assert out["numberShapes"] == [("999999999", 1), ("99-999", 1)]
