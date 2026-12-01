"""Shared test setup.

Issue 448 slice 2: the military handlers follow the role allocator's plan. The older tests of the
handlers were written for the behaviour that remains when there is no plan (the allocator failed:
demand-driven garrison, a force drafted from the spare units), so those modules run with the plan
switched off unless a test is marked `planned`. The planned behaviour has its own tests
(`test_military_plan.py`).
"""

import pytest

from civ6_ai.policies import military as military_module

WITHOUT_PLAN = {
    "test_policy_military",
    "test_policy_defence",
    "test_recapture",
    "test_suspected_camp",
    "test_unit_roles",
}


def pytest_configure(config):
    config.addinivalue_line("markers", "planned: run the handlers with the allocator's plan")


@pytest.fixture(autouse=True)
def _handlers_without_plan(request, monkeypatch):
    if request.module.__name__ in WITHOUT_PLAN and "planned" not in request.keywords:

        def no_plan(policy, t):
            policy._role_plan = None

        monkeypatch.setattr(military_module, "start_plan", no_plan)
