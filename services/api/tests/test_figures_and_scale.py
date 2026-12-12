"""Decks show each figure once, with the scale the report states.

Both cases come from a live 8-slide deck built from a public results release: the model
listed net income twice (from a table and from the text that repeats it), so two slides
showed the same figure, and amounts like "SAR 350,210" lost the report's "in millions".
"""

import asyncio
import json
from copy import deepcopy
from pathlib import Path

import pytest

from financial_slides_api.domain.analysis import ProviderAnalysis, ProviderTelemetry
from financial_slides_api.domain.generation import InsufficientEvidenceError
from financial_slides_api.services.analysis import (
    FinancialAnalysisService,
    build_analysis_request,
    show_stated_scale,
)
from financial_slides_api.services.generation import build_slide_spec

ROOT = Path(__file__).resolve().parents[3]
TEXT_EXAMPLE = ROOT / "packages/contracts/examples/extracted-document-text-v0.1.json"

FY_2025 = {"type": "year", "label": "FY 2025", "startDate": "2025-01-01",
           "endDate": "2025-12-31"}


def _sar_metric(metric_id: str, name: str, value: float, page: int) -> dict:
    return {
        "id": metric_id,
        "name": name,
        "displayedValue": f"SAR {value:,.0f}",
        "value": value,
        "normalizedValue": value,
        "unit": {"kind": "currency", "code": "SAR", "scaleFactor": 1},
        "period": deepcopy(FY_2025),
        "evidence": [{"documentId": "document-release", "pageNumber": page,
                      "blockId": f"block-{metric_id}"}],
        "confidence": 1,
    }


def _finding(finding_id: str, statement: str, metric_ids: list[str], page: int) -> dict:
    return {
        "id": finding_id,
        "kind": "trend",
        "title": statement,
        "statement": statement,
        "metricIds": metric_ids,
        "evidence": [{"documentId": "document-release", "pageNumber": page,
                      "blockId": f"block-{finding_id}"}],
        "confidence": 1,
    }


def _intent(intent_id: str, title: str, metric_ids: list[str], finding_ids: list[str],
            priority: int) -> dict:
    return {
        "id": intent_id,
        "purpose": "kpi",
        "title": title,
        "findingIds": finding_ids,
        "metricIds": metric_ids,
        "preferredVisual": "kpi",
        "priority": priority,
    }


def release_analysis() -> dict:
    """The live deck's shape: net income listed twice under two slide plans."""

    metrics = [
        _sar_metric("net-income-table", "Net income", 350_210, 3),
        _sar_metric("revenue", "Revenue and other income related to sales", 1_671_204, 4),
        _sar_metric("net-income-text", "Net Income", 350_210, 5),
        _sar_metric("operating-costs", "Operating costs", 964_382, 5),
        _sar_metric("capex", "Capital expenditures", 197_812, 6),
    ]
    findings = [
        _finding("finding-net-income", "Net income fell on lower revenue.",
                 ["net-income-text"], 5),
    ]
    intents = [
        _intent("slide-results", "Key Financial Results", ["net-income-table"], [], 1),
        _intent("slide-revenue", "Revenue Declined on Lower Prices", ["revenue"], [], 2),
        _intent("slide-net-income", "Net Income Trend", ["net-income-text"],
                ["finding-net-income"], 3),
    ]
    return {
        "schemaVersion": "0.2",
        "analysisId": "analysis-release",
        "sourceDocumentIds": ["document-release"],
        "executiveSummary": ["Net income and revenue fell in 2025."],
        "metrics": metrics,
        "findings": findings,
        "slideIntents": intents,
    }


def _shown_figures(spec: dict) -> list[tuple[str, str, str]]:
    return [
        (
            component["label"].lower(),
            component["value"]["period"]["label"],
            component["value"]["displayedValue"],
        )
        for slide in spec["slides"]
        for component in slide["components"]
        if component["type"] == "metric"
    ]


def test_a_figure_listed_twice_is_shown_on_one_slide_only() -> None:
    spec = build_slide_spec(release_analysis(), "management-review", 6, density="balanced")

    figures = _shown_figures(spec)
    assert len(figures) == len(set(figures))
    assert figures.count(("net income", "FY 2025", "SAR 350,210")) == 1
    assert len(spec["slides"]) == 6


def test_a_slide_plan_whose_figure_is_already_shown_uses_its_finding() -> None:
    spec = build_slide_spec(release_analysis(), "management-review", 6, density="balanced")

    net_income_trend = next(slide for slide in spec["slides"]
                            if slide["title"] == "Net Income Trend")
    assert [component["type"] for component in net_income_trend["components"]] == ["insight"]
    assert net_income_trend["components"][0]["statement"] == "Net income fell on lower revenue."


def test_a_slide_plan_uses_its_next_figure_when_the_first_is_already_shown() -> None:
    analysis = release_analysis()
    analysis["slideIntents"][2]["metricIds"] = ["net-income-text", "operating-costs"]

    spec = build_slide_spec(analysis, "management-review", 5, density="balanced")

    net_income_trend = next(slide for slide in spec["slides"]
                            if slide["title"] == "Net Income Trend")
    assert net_income_trend["components"][0]["label"] == "Operating costs"
    assert len(_shown_figures(spec)) == len(set(_shown_figures(spec)))


def test_repeated_figures_do_not_count_toward_the_slide_count() -> None:
    analysis = release_analysis()
    analysis["findings"] = []
    analysis["slideIntents"][2]["findingIds"] = []
    analysis["metrics"] = analysis["metrics"][:3]

    # Two distinct figures, so a title slide plus two content slides at most.
    with pytest.raises(InsufficientEvidenceError):
        build_slide_spec(analysis, "management-review", 4, density="balanced")


def _document(*blocks: str | tuple[str, list[dict]]) -> dict:
    document = json.loads(TEXT_EXAMPLE.read_text(encoding="utf-8"))
    page = deepcopy(document["pages"][0])
    page["pageNumber"] = 1
    page["blocks"] = [
        {
            "id": f"block-{order}",
            "type": "text",
            "order": order,
            "text": text if isinstance(text, str) else text[0],
            "source": {"sourceId": "source-text-001", "pageNumber": 1,
                       "sectionPath": ["Pasted input"]},
            "confidence": 1,
            "extraction": {"method": "pasted_text"},
            "warnings": [],
            **({} if isinstance(text, str) else {"numericValues": text[1]}),
        }
        for order, text in enumerate(blocks)
    ]
    document["pages"] = [page]
    return document


def _metric_named(analysis: dict, name: str) -> dict:
    return next(metric for metric in analysis["metrics"] if metric["name"] == name)


def test_amounts_take_the_scale_the_report_states_once() -> None:
    request = build_analysis_request(
        _document("All amounts in millions of Saudi riyals unless otherwise stated."),
        "balanced",
        4,
    )
    analysis = release_analysis()
    per_share = _sar_metric("dividend", "Dividend per share", 2, 1)
    billions = _sar_metric("adjusted", "Adjusted net income", 104.7, 1)
    billions["displayedValue"] = "$104.7 billion"
    analysis["metrics"].extend([per_share, billions])

    show_stated_scale(analysis, request)

    assert _metric_named(analysis, "Net income")["displayedValue"] == "SAR 350,210 million"
    assert _metric_named(analysis, "Operating costs")["displayedValue"] == "SAR 964,382 million"
    assert _metric_named(analysis, "Dividend per share")["displayedValue"] == "SAR 2"
    assert _metric_named(analysis, "Adjusted net income")["displayedValue"] == "$104.7 billion"
    # Only the shown text changes; the checked value stays the source's number.
    assert _metric_named(analysis, "Net income")["normalizedValue"] == 350_210


def test_amounts_stay_as_written_when_the_report_states_no_scale() -> None:
    request = build_analysis_request(_document("Results for the year."), "balanced", 4)
    analysis = release_analysis()

    show_stated_scale(analysis, request)

    assert _metric_named(analysis, "Net income")["displayedValue"] == "SAR 350,210"


class _ModelThatOmitsTheScale:
    """Stands in for the hosted model: grounded figures, written as the text has them."""

    name = "test-model"
    model = "test-model-v1"

    async def analyze(self, request, feedback):
        block, number = next((block, number) for block in request.blocks
                             for number in block.numbers if number.currency)
        metric = {
            "id": "net-income",
            "name": "Net income",
            "displayedValue": number.displayed_value,
            "value": number.value,
            "normalizedValue": number.value,
            "unit": {"kind": "currency", "code": number.currency, "scaleFactor": 1},
            "period": deepcopy(FY_2025) | {"label": number.period or "FY 2025"},
            "evidence": [{"documentId": request.document_id, "pageNumber": block.page_number,
                          "blockId": block.block_id}],
            "confidence": 1,
        }
        output = {
            "schemaVersion": "0.2",
            "analysisId": "analysis-model",
            "sourceDocumentIds": [request.document_id],
            "executiveSummary": ["Net income was reported for 2025."],
            "metrics": [metric],
            "findings": [
                _finding("finding-net-income", "Net income was SAR 350,210 in FY 2025.",
                         ["net-income"], block.page_number)
                | {"evidence": deepcopy(metric["evidence"])},
            ],
            "slideIntents": [
                _intent("slide-net-income", "Net income", ["net-income"],
                        ["finding-net-income"], 1),
            ],
        }
        return ProviderAnalysis(
            output=output,
            telemetry=ProviderTelemetry(provider=self.name, model=self.model),
        )


def test_model_output_gets_the_stated_scale_after_its_figures_are_checked() -> None:
    document = _document(
        "All amounts in millions of Saudi riyals unless otherwise stated.",
        ("Net income for FY 2025 was SAR 350,210.",
         [{"displayedValue": "SAR 350,210", "value": 350210, "currency": "SAR",
           "period": "FY 2025"}]),
    )
    service = FinancialAnalysisService(_ModelThatOmitsTheScale())

    result = asyncio.run(service.analyze(document, slide_count=4))

    metric = result.analysis["metrics"][0]
    assert result.telemetry.provider == "test-model"
    assert metric["displayedValue"] == "SAR 350,210 million"
    assert metric["normalizedValue"] == 350_210
