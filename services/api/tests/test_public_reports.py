"""Every public report excerpt passes every check, and the checks do catch problems."""

from copy import deepcopy

import pytest

from financial_slides_api.domain.analysis import stated_scale
from financial_slides_api.domain.facts import period_stated
from financial_slides_api.public_reports import (
    CHECKS,
    PublicReport,
    answer_problems,
    deck_problems,
    load_reports,
    reading_problems,
)

REPORTS = load_reports()


def test_at_least_four_public_reports_are_checked() -> None:
    assert len(REPORTS) >= 4


@pytest.mark.parametrize("check", sorted(CHECKS))
@pytest.mark.parametrize("report", REPORTS, ids=[report.id for report in REPORTS])
def test_public_report(report: PublicReport, check: str) -> None:
    assert CHECKS[check](report) == []


def report(report_id: str) -> PublicReport:
    found = next(item for item in REPORTS if item.id == report_id)
    return PublicReport(found.id, deepcopy(found.data))


def test_a_wrong_expected_period_is_reported() -> None:
    changed = report("sabic-fy2025-results")
    changed.data["expectedReadings"][0]["period"] = "FY 2025"

    assert reading_problems(changed) == ["27.95 in results: period 'Q4 2025', expected 'FY 2025'"]


def test_a_figure_that_is_not_read_is_reported() -> None:
    changed = report("aramco-fy2025-results")
    changed.data["expectedReadings"].append(
        {"block": "gearing", "displayed": "4.6%", "period": "2024"}
    )

    assert reading_problems(changed) == ["4.6% in gearing: not read as a figure"]


def test_a_wrong_answer_the_checks_let_through_is_reported() -> None:
    changed = report("aramco-fy2025-results")
    changed.data["wrongAnswers"] = [
        {
            "why": "not actually wrong",
            "metric": "adjusted-net-income-fy",
            "change": {},
            "error": "anything",
        }
    ]

    problems = answer_problems(changed)

    assert len(problems) == 1
    assert problems[0].startswith("wrong answer accepted (not actually wrong)")


def test_a_correct_answer_the_checks_reject_is_reported() -> None:
    changed = report("maaden-fy2025-results")
    changed.data["modelAnswer"][0]["period"] = "FY 2021"

    assert answer_problems(changed)[0] == (
        "correct answer rejected: metric ebitda-fy period 'FY 2021' is not stated for it in "
        "the report"
    )


def test_a_fallback_deck_that_cannot_be_built_is_reported() -> None:
    changed = report("aramco-fy2025-results")
    changed.data["pages"] = [[{"id": "units", "text": "All amounts in millions."}]]
    changed.data["fallbackDeck"] = {"slides": 4}

    assert deck_problems(changed)[0].startswith("fallback deck failed: insufficient_evidence")


@pytest.mark.parametrize(
    ("text", "scale"),
    [
        ("All amounts in millions unless otherwise stated", "million"),
        ("All amounts in SAR billion unless otherwise stated", "billion"),
        ("Amounts are stated in USD thousands.", "thousand"),
        ("Revenue grew by 5 billion.", None),
    ],
)
def test_scale_statements(text: str, scale: str | None) -> None:
    assert stated_scale([text]) == scale


@pytest.mark.parametrize(
    ("label", "text", "stated"),
    [
        ("Q4 2025", "(mn) FY 25 FY 24 4Q 25 3Q 25", True),
        ("Q4 2025", "Revenue | Q4-FY25 | Q4-FY24", True),
        ("Q4 2025", "Three Months Ended Dec 31, 2025", True),
        ("Q3 2025", "Three Months Ended Dec 31, 2025", False),
        ("FY 2025", "(mn) FY 25 FY 24", True),
        ("FY 2023", "(mn) FY 25 FY 24", False),
    ],
)
def test_short_and_worded_periods_count_as_stated(label: str, text: str, stated: bool) -> None:
    assert period_stated(label, text) is stated
