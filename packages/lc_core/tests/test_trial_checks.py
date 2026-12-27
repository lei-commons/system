"""The one-number-shape check (docs/source-trials.md item 6): one main shape, or the source's declared schemes."""

from lc_core.trial_checks import MAIN_SHAPE_PCT, judge

BASE = {"records": 1000, "statusUnmapped": 0, "anomalies": {}, "actions": {}, "anomalousPct": 0.0}


def one_shape(**quality):
    return judge({**BASE, **quality}, today="2026-12-27")["checks"]["oneNumberShape"]


def test_one_main_shape_passes_as_before_and_undeclared_sources_are_unchanged():
    assert MAIN_SHAPE_PCT == 95
    assert one_shape(mainShapeShare=95.0) and one_shape(mainShapeShare=100.0)
    assert not one_shape(mainShapeShare=94.9) and not one_shape() and not one_shape(mainShapeShare=True)
    # a share with no declared schemes behind it is ignored
    assert not one_shape(mainShapeShare=71.0, schemeShare=100.0)


def test_declared_schemes_pass_when_enough_numbers_match_one():
    colombia = {"NIT": 1_711_817, "chamber-matrícula": 621_698, "(none)": 0}
    assert one_shape(mainShapeShare=71.0, numberSchemes=colombia, schemeShare=100.0)
    assert one_shape(mainShapeShare=6.0, numberSchemes={"court register number": 950, "(none)": 50}, schemeShare=95.0)


def test_declared_schemes_still_fail_when_numbers_match_none():
    # the check's purpose: a mapper reading the wrong column as the number still fails, schemes or not
    wrong = {"NIT": 100, "chamber-matrícula": 200, "(none)": 700}
    assert not one_shape(mainShapeShare=71.0, numberSchemes=wrong, schemeShare=30.0)
    assert not one_shape(mainShapeShare=6.0, numberSchemes={"court register number": 949, "(none)": 51}, schemeShare=94.9)
    assert not one_shape(mainShapeShare=6.0, numberSchemes={"x": 1}, schemeShare=None)
