from financial_slides_worker.extraction.finance_numbers import enrich_financial_numbers
from financial_slides_worker.extraction.models import TextSource
from financial_slides_worker.extraction.service import ExtractionService


def test_pasted_text_preserves_currency_scale_and_period() -> None:
    result = ExtractionService().extract_text(
        TextSource("Revenue reached SAR 12.4 billion in FY2025.")
    )

    value = result.document["pages"][0]["blocks"][0]["numericValues"][0]

    assert value == {
        "displayedValue": "SAR 12.4 billion",
        "value": 12_400_000_000,
        "currency": "SAR",
        "scaleFactor": 1_000_000_000,
        "period": "FY2025",
    }


def test_table_values_inherit_header_financial_context() -> None:
    document = {
        "pages": [
            {
                "blocks": [
                    {
                        "type": "table",
                        "cells": [
                            {"row": 0, "column": 0, "text": ""},
                            {"row": 0, "column": 1, "text": "FY2025"},
                            {"row": 0, "column": 2, "text": "FY2024"},
                            {"row": 1, "column": 0, "text": "Revenue (SAR million)"},
                            {"row": 1, "column": 1, "text": "4,007"},
                            {"row": 1, "column": 2, "text": "(3,500)"},
                        ],
                    }
                ]
            }
        ]
    }

    enrich_financial_numbers(document)
    cells = document["pages"][0]["blocks"][0]["cells"]

    assert cells[4]["numericValue"] == {
        "displayedValue": "4,007",
        "value": 4_007_000_000,
        "currency": "SAR",
        "scaleFactor": 1_000_000,
        "period": "FY2025",
    }
    assert cells[5]["numericValue"] == {
        "displayedValue": "(3,500)",
        "value": -3_500_000_000,
        "currency": "SAR",
        "scaleFactor": 1_000_000,
        "period": "FY2024",
    }


def test_existing_structured_values_are_not_rewritten() -> None:
    document = {
        "pages": [
            {
                "blocks": [
                    {
                        "type": "text",
                        "text": "Revenue $12.4 million in Q2 2026",
                        "numericValues": [
                            {
                                "displayedValue": "$12.4 million",
                                "value": 12_400_000,
                                "currency": "USD",
                                "scaleFactor": 1_000_000,
                                "period": "Q2 2026",
                            }
                        ],
                    }
                ]
            }
        ]
    }

    before = document["pages"][0]["blocks"][0]["numericValues"].copy()
    enrich_financial_numbers(document)

    assert document["pages"][0]["blocks"][0]["numericValues"] == before


def _line_values(text: str) -> list[dict]:
    document = {"pages": [{"blocks": [{"type": "text", "text": text}]}]}
    enrich_financial_numbers(document)
    return document["pages"][0]["blocks"][0]["numericValues"]


def test_each_figure_takes_the_period_stated_beside_it() -> None:
    values = _line_values("Adjusted net income: $104.7 billion (FY 2025) / $25.1 billion (Q4)")

    assert [(value["displayedValue"], value.get("period")) for value in values] == [
        ("$104.7 billion", "FY 2025"),
        ("$25.1 billion", "Q4 2025"),
    ]


def test_a_year_is_not_read_as_an_amount() -> None:
    values = _line_values("Capital investment of $52.2 billion in 2025, $1.0 billion lower YoY")

    assert [value["displayedValue"] for value in values] == ["$52.2 billion", "$1.0 billion"]
    assert all(value["value"] < 100_000_000_000 for value in values)


def test_worded_quarters_and_years_become_periods() -> None:
    quarter = _line_values("Revenue for the fourth quarter of 2025 was SAR 416,290.")
    year = _line_values("Operating costs for the twelve months of 2025 were SAR 964,382.")

    assert quarter[0]["period"] == "Q4 2025"
    assert year[0]["period"] == "FY 2025"


def test_a_bare_quarter_without_a_year_gets_no_invented_period() -> None:
    values = _line_values("Base dividend of $21.89 billion for Q4, to be paid in Q1 2026")

    assert "period" not in values[0]


def test_currency_beside_another_figure_is_not_inherited() -> None:
    values = _line_values("Buyback of up to $3.0 billion over 18 months")

    assert [value["displayedValue"] for value in values] == ["$3.0 billion"]
