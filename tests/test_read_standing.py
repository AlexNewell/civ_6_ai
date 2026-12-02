from types import SimpleNamespace

from civ6_ai.orchestrator import read_standing


def _overview(**extra):
    base = dict(score=10, num_cities=1, total_population=2, rankings=None)
    base.update(extra)
    return SimpleNamespace(**base)


def test_explored_land_is_read_when_the_overview_has_it():
    # Issue 462: exploration is judged by revealed land per turn.
    got = read_standing(_overview(explored_land=120, total_land=900))
    assert got["explored_land"] == 120
    assert got["total_land"] == 900


def test_missing_explored_land_leaves_the_rest():
    got = read_standing(_overview())
    assert "explored_land" not in got and "total_land" not in got
    assert got["score"] == 10
