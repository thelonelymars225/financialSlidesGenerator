"""Period, currency and unit wording found in public reports."""

import pytest

from financial_slides_worker.extraction.finance_numbers import (
    _numbers,
    _period_matches,
    enrich_financial_numbers,
)


@pytest.mark.parametrize(
    ("text", "period"),
    [
        ("Three Months Ended Dec 31, 2025", "Q4 2025"),
        ("Three Months Ended Sep 30, 2025", "Q3 2025"),
        ("Twelve Months Ended Dec 31, 2024", "FY 2024"),
        ("six months ended 30 June 2026", "H1 2026"),
        ("nine months ended September 30, 2025", "9M 2025"),
        ("FY 25", "FY 2025"),
        ("FY25", "FY 2025"),
        ("4Q 25", "Q4 2025"),
        ("Q4-FY24", "Q4 2024"),
        ("Twelve months 2025", "FY 2025"),
        ("FY 2025", "FY 2025"),
    ],
)
def test_period_wording(text: str, period: str) -> None:
    assert [label for *_, label in _period_matches(text)] == [period]


def test_a_day_of_the_month_inside_a_period_is_not_a_figure() -> None:
    assert _numbers("Three Months Ended Dec 31, 2025: 27.95") == [
        {"displayedValue": "27.95", "value": 27.95, "period": "Q4 2025"}
    ]


def test_the_saudi_riyal_sign_and_a_b_for_billion() -> None:
    assert _numbers("FY2025 net profit of \u20c17.3B.") == [
        {
            "displayedValue": "\u20c17.3B",
            "value": 7_300_000_000,
            "scaleFactor": 1_000_000_000,
            "currency": "SAR",
            "period": "FY2025",
        }
    ]


def table(*rows: list[str]) -> dict:
    return {
        "pages": [
            {
                "blocks": [
                    {
                        "type": "table",
                        "cells": [
                            {"row": row, "column": column, "text": text}
                            for row, cells in enumerate(rows)
                            for column, text in enumerate(cells)
                        ],
                    }
                ]
            }
        ]
    }


def test_a_value_far_below_its_header_keeps_the_header_and_unit_note() -> None:
    document = enrich_financial_numbers(
        table(
            ["SAR (million)", "FY25", "FY24"],
            ["Revenue", "38,578", "32,546"],
            ["EBITDA", "16,159", "12,390"],
            ["Net profit", "7,348", "2,872"],
        )
    )
    cells = document["pages"][0]["blocks"][0]["cells"]
    net_profit = next(cell for cell in cells if cell["text"] == "7,348")

    assert net_profit["numericValue"] == {
        "displayedValue": "7,348",
        "value": 7_348_000_000,
        "scaleFactor": 1_000_000,
        "currency": "SAR",
        "period": "FY 2025",
    }
