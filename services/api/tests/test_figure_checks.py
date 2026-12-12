"""Figures are checked against the words of the blocks they cite."""

import asyncio
from copy import deepcopy

import pytest

from financial_slides_api.domain.analysis import ProviderAnalysis, ProviderTelemetry
from financial_slides_api.domain.facts import (
    CitedText,
    figure_errors,
    number_stated,
    period_stated,
    scale_stated,
    written_number,
)
from financial_slides_api.services.analysis import (
    FinancialAnalysisService,
    build_analysis_request,
    grounding_errors,
)

DOCUMENT_ID = "northwind-annual"
PROSE = "Revenue for FY 2025 was $1,240, up from $1,105 in FY 2024."


def block(block_id: str, text: str, order: int, page: int) -> dict:
    return {
        "id": block_id,
        "type": "text",
        "order": order,
        "text": text,
        "source": {"sourceId": "source-northwind", "pageNumber": page, "sectionPath": ["Report"]},
        "confidence": 1,
        "extraction": {"method": "pasted_text"},
        "warnings": [],
    }


def document(*pages: list[tuple[str, str]]) -> dict:
    return {
        "schemaVersion": "0.1",
        "documentId": DOCUMENT_ID,
        "source": {
            "sourceId": "source-northwind",
            "inputType": "text",
            "mediaType": "text/plain",
        },
        "pages": [
            {
                "pageNumber": number,
                "width": 612,
                "height": 792,
                "coordinateUnit": "pt",
                "blocks": [
                    block(block_id, text, order, number)
                    for order, (block_id, text) in enumerate(page)
                ],
            }
            for number, page in enumerate(pages, start=1)
        ],
        "warnings": [],
    }


def metric(
    block_id: str,
    displayed: str,
    value: float,
    *,
    period: str = "FY 2025",
    unit: dict | None = None,
    page: int = 1,
) -> dict:
    unit = unit or {"kind": "currency", "code": "USD", "scaleFactor": 1}
    year = period[-4:]
    return {
        "id": "revenue",
        "name": "Revenue",
        "displayedValue": displayed,
        "value": value,
        "normalizedValue": value * unit["scaleFactor"],
        "unit": unit,
        "period": {
            "type": "year",
            "label": period,
            "startDate": f"{year}-01-01",
            "endDate": f"{year}-12-31",
        },
        "evidence": [{"documentId": DOCUMENT_ID, "pageNumber": page, "blockId": block_id}],
        "confidence": 0.9,
    }


def analysis(*metrics: dict) -> dict:
    return {
        "schemaVersion": "0.2",
        "analysisId": "analysis-1",
        "sourceDocumentIds": [DOCUMENT_ID],
        "executiveSummary": ["Revenue grew."],
        "metrics": list(metrics),
        "findings": [
            {
                "id": "growth",
                "kind": "trend",
                "title": "Revenue grew",
                "statement": "Revenue grew year on year.",
                "metricIds": [metrics[0]["id"]],
                "evidence": deepcopy(metrics[0]["evidence"]),
                "confidence": 0.9,
            }
        ],
        "slideIntents": [
            {
                "id": "slide-revenue",
                "purpose": "kpi",
                "title": "Revenue",
                "findingIds": ["growth"],
                "metricIds": [metrics[0]["id"]],
                "preferredVisual": "kpi",
                "priority": 1,
            }
        ],
    }


def errors_for(source: dict, *metrics: dict) -> tuple[str, ...]:
    return grounding_errors(analysis(*metrics), build_analysis_request(source))


def test_the_period_stated_for_a_figure_passes_even_when_a_later_year_follows() -> None:
    # The automatic first reading tags $1,240 as FY 2024; the model's FY 2025 is right.
    source = document([("p1", PROSE)])

    assert errors_for(source, metric("p1", "$1,240", 1240)) == ()


def test_the_earlier_figure_in_the_same_sentence_is_also_accepted() -> None:
    source = document([("p1", PROSE)])

    assert errors_for(source, metric("p1", "$1,105", 1105, period="FY 2024")) == ()


def test_a_period_the_block_never_states_is_rejected() -> None:
    source = document([("p1", PROSE)])

    errors = errors_for(source, metric("p1", "$1,240", 1240, period="FY 2023"))

    assert errors == ("metric revenue period 'FY 2023' is not stated for it in the report",)


def test_a_figure_missing_from_its_cited_block_is_rejected() -> None:
    source = document([("p1", PROSE), ("p2", "Margins held steady in FY 2025.")])

    errors = errors_for(source, metric("p2", "$1,240", 1240))

    assert "metric revenue figure 1,240 is not written in its cited block" in errors


def test_a_changed_figure_is_rejected() -> None:
    source = document([("p1", PROSE)])

    errors = errors_for(source, metric("p1", "$1,250", 1250))

    assert "metric revenue figure 1,250 is not written in its cited block" in errors


def test_a_scale_folded_into_the_value_gets_a_clear_correction() -> None:
    source = document([("p1", "Net income for FY 2025 was $12.4 million.")])
    wrong = metric("p1", "$12.4 million", 12_400_000)

    errors = errors_for(source, wrong)

    assert any("value must be the number as written (12.4)" in error for error in errors)


def test_a_stated_scale_passes_when_it_sits_in_value_and_scale_factor() -> None:
    source = document([("p1", "Net income for FY 2025 was $12.4 million.")])
    millions = {"kind": "currency", "code": "USD", "scaleFactor": 1_000_000}

    assert errors_for(source, metric("p1", "$12.4 million", 12.4, unit=millions)) == ()


def test_a_scale_stated_once_for_the_whole_report_is_found() -> None:
    source = document(
        [("intro", "All amounts are in SAR millions unless stated otherwise.")],
        [("heading", "Results for FY 2025"), ("row", "Net income | 350,210")],
    )
    millions = {"kind": "currency", "code": "SAR", "scaleFactor": 1_000_000}

    assert errors_for(source, metric("row", "350,210", 350_210, unit=millions, page=2)) == ()


def test_a_scale_the_report_never_states_is_rejected() -> None:
    source = document([("p1", "Net income for FY 2025 was SAR 350,210.")])
    millions = {"kind": "currency", "code": "SAR", "scaleFactor": 1_000_000}

    errors = errors_for(source, metric("p1", "SAR 350,210", 350_210, unit=millions))

    assert errors == ("metric revenue scale 1e+06 is not stated in the report",)


def test_a_currency_the_report_never_states_is_rejected() -> None:
    source = document([("p1", "Revenue for FY 2025 was 1,240.")])
    euros = {"kind": "currency", "code": "EUR", "scaleFactor": 1}

    errors = errors_for(source, metric("p1", "1,240", 1240, unit=euros))

    assert errors == ("metric revenue currency EUR is not stated in the report",)


def test_a_table_row_takes_its_period_from_its_page() -> None:
    source = document([("heading", "Income statement, FY 2025"), ("row", "Revenue | $1,240")])

    assert errors_for(source, metric("row", "$1,240", 1240)) == ()


def test_a_block_that_names_a_year_decides_the_period_itself() -> None:
    source = document(
        [("heading", "Outlook for FY 2026"), ("p1", "Revenue in FY 2025 was $1,240.")]
    )

    errors = errors_for(source, metric("p1", "$1,240", 1240, period="FY 2026"))

    assert errors == ("metric revenue period 'FY 2026' is not stated for it in the report",)


@pytest.mark.parametrize(
    ("label", "text", "stated"),
    [
        ("Q4 2025", "Revenue in the fourth quarter of 2025 was $310.", True),
        ("Q4 2025", "Q4 2025 revenue was $310.", True),
        ("Q3 2025", "Revenue in the fourth quarter of 2025 was $310.", False),
        ("H1 2025", "Revenue for the six months ended 30 June 2025 was $600.", True),
        ("FY 2025", "Revenue for FY25 was $1,240.", True),
        ("FY 2025", "Revenue for 2024 was $1,105.", False),
    ],
)
def test_period_wording(label: str, text: str, stated: bool) -> None:
    assert period_stated(label, text) is stated


def test_percentages_must_be_written_as_percentages() -> None:
    source = document([("p1", "Gross margin for FY 2025 was 38.5%.")])
    percent = {"kind": "percentage", "code": "%", "scaleFactor": 0.01}

    assert errors_for(source, metric("p1", "38.5%", 38.5, unit=percent)) == ()


def test_written_numbers_ignore_separators_and_trailing_commas() -> None:
    assert written_number("$1,240,") == ("1,240", 1240)
    assert written_number("(1,234)") == ("1,234", 1234)
    assert written_number("n/a") is None
    assert number_stated(1240, "revenue of 1240 dollars")
    assert number_stated(1240, "revenue of $1,240, up")
    assert not number_stated(1240, "revenue of $11,240")


def test_scale_words() -> None:
    assert scale_stated(1_000_000, "SAR 350,210 mn")
    assert scale_stated(1_000_000, "$12.4m")
    assert scale_stated(1_000, "(in '000s)")
    assert scale_stated(1_000_000_000, "SAR 1.2 billion")
    assert not scale_stated(1_000_000, "SAR 350,210")


def test_figure_errors_read_the_widest_text_only_for_scale_and_currency() -> None:
    cited = CitedText(
        blocks=("Revenue | 1,240",),
        page="Income statement FY 2025",
        document="All figures in USD thousands",
    )
    thousands = {"kind": "currency", "code": "USD", "scaleFactor": 1_000}

    assert figure_errors(metric("row", "1,240", 1240, unit=thousands), cited) == ()


class ScriptedModel:
    def __init__(self, output: dict) -> None:
        self.output = output
        self.calls = 0

    async def analyze(self, request, validation_feedback) -> ProviderAnalysis:
        del request, validation_feedback
        self.calls += 1
        return ProviderAnalysis(
            output=deepcopy(self.output),
            telemetry=ProviderTelemetry(provider="deepseek", model="test"),
        )


def test_the_model_answer_that_failed_the_live_check_is_now_accepted() -> None:
    # Live run 48911229477 failed with analysis_ungrounded_output on this sentence.
    # The extraction step's first reading of that sentence, as it was on the live run.
    source = document([("p1", PROSE)])
    source["pages"][0]["blocks"][0]["numericValues"] = [
        {"displayedValue": "$1,240,", "value": 1240, "currency": "USD", "period": "FY 2024"},
        {"displayedValue": "$1,105", "value": 1105, "currency": "USD", "period": "FY 2024"},
    ]
    model = ScriptedModel(analysis(metric("p1", "$1,240", 1240)))

    result = asyncio.run(FinancialAnalysisService(model, max_repair_attempts=0).analyze(source))

    assert model.calls == 1
    assert result.telemetry.fallback_used is False
    assert result.analysis["metrics"][0]["period"]["label"] == "FY 2025"
