"""A period belongs to the figure nearest it, and a figure ends at its last digit."""

import pytest

from financial_slides_worker.extraction.models import TextSource
from financial_slides_worker.extraction.service import ExtractionService


def figures(text: str) -> list[tuple[str, str | None]]:
    document = ExtractionService().extract_text(TextSource(text)).document
    block = document["pages"][0]["blocks"][0]
    return [(value["displayedValue"], value.get("period")) for value in block["numericValues"]]


def test_a_later_period_after_another_figure_belongs_to_that_figure() -> None:
    assert figures("Revenue for FY 2025 was $1,240, up from $1,105 in FY 2024.") == [
        ("$1,240", "FY 2025"),
        ("$1,105", "FY 2024"),
    ]


def test_a_figure_ends_at_its_last_digit_not_at_a_comma() -> None:
    assert figures("Revenue was $1,240, ahead of plan, in FY 2025.")[0][0] == "$1,240"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Revenue of $1,240 in FY 2025.", [("$1,240", "FY 2025")]),
        (
            "In FY 2025 revenue was $10.5 and costs were $5.2.",
            [("$10.5", "FY 2025"), ("$5.2", "FY 2025")],
        ),
        (
            "$104.7 billion (FY 2025) / $25.1 billion (Q4)",
            [("$104.7 billion", "FY 2025"), ("$25.1 billion", "Q4 2025")],
        ),
    ],
)
def test_periods_stated_once_or_right_after_a_figure_still_apply(
    text: str, expected: list[tuple[str, str | None]]
) -> None:
    assert figures(text) == expected
