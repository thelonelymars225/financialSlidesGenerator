"""Figures are read one way, and the fallback is held to the model's checks."""

import asyncio
from copy import deepcopy

from financial_slides_api.domain.analysis import (
    AnalysisSourceBlock,
    ProviderAnalysis,
    ProviderTelemetry,
    SourceNumber,
)
from financial_slides_api.infrastructure.deterministic_analysis import (
    DeterministicAnalysisProvider,
    _Fact,
    _passes_figure_checks,
)
from financial_slides_api.services.analysis import (
    FinancialAnalysisService,
    build_analysis_request,
)
from test_figure_checks import PROSE, document


def numbers(source: dict) -> list[tuple]:
    request = build_analysis_request(source)
    return [
        (number.displayed_value, number.currency, number.scale_factor, number.period)
        for block in request.blocks
        for number in block.numbers
    ]


def test_a_block_without_figures_is_read_with_the_extraction_rules() -> None:
    # The old second reader knew only "$" and "Q1 2025" style periods.
    source = document([("p1", "Net income for FY 2025 was SAR 350,210 million.")])

    assert numbers(source) == [("SAR 350,210 million", "SAR", 1_000_000, "FY 2025")]


def test_a_later_period_after_another_figure_belongs_to_that_figure() -> None:
    assert numbers(document([("p1", PROSE)])) == [
        ("$1,240", "USD", None, "FY 2025"),
        ("$1,105", "USD", None, "FY 2024"),
    ]


def test_figures_the_extraction_step_already_read_are_kept() -> None:
    source = document([("p1", PROSE)])
    source["pages"][0]["blocks"][0]["numericValues"] = [
        {"displayedValue": "$1,240", "value": 1240, "currency": "USD", "period": "FY 2025"}
    ]

    assert numbers(source) == [("$1,240", "USD", None, "FY 2025")]


def test_the_document_passed_in_is_left_unchanged() -> None:
    source = document([("p1", PROSE)])
    original = deepcopy(source)

    build_analysis_request(source)

    assert source == original


def fallback_metrics(source: dict) -> list[tuple[str, str, str]]:
    result = asyncio.run(
        FinancialAnalysisService(DeterministicAnalysisProvider()).analyze(source, slide_count=4)
    )
    return [
        (metric["name"], metric["displayedValue"], metric["period"]["label"])
        for metric in result.analysis["metrics"]
    ]


def test_the_fallback_takes_a_period_from_the_words_beside_the_figure() -> None:
    # Before, the fallback dropped revenue here: its wording said FY 2025 and the
    # extraction step had recorded FY 2024.
    source = document([("p1", PROSE), ("p2", "Operating profit for FY 2025 was $310.")])

    assert fallback_metrics(source) == [
        ("Revenue", "$1,240", "FY 2025"),
        ("Operating profit", "$310", "FY 2025"),
    ]


def test_the_fallback_drops_a_figure_that_fails_the_model_checks() -> None:
    source = document([("p1", "Revenue for FY 2025 was $1,240.")])
    request = build_analysis_request(source)
    block = request.blocks[0]

    def fact(period: str, displayed: str = "$1,240") -> _Fact:
        number = SourceNumber(displayed, 1240, None, "USD", None, period)
        return _Fact(block, number, "Revenue", period)

    assert _passes_figure_checks(fact("FY 2025"), request)
    assert not _passes_figure_checks(fact("FY 2023"), request)
    other = AnalysisSourceBlock(1, "missing", "text", "Nothing here", ())
    assert not _passes_figure_checks(
        _Fact(other, fact("FY 2025").number, "Revenue", "FY 2025"), request
    )


class RejectedModel:
    """A model whose answers never pass the checks, so the fallback runs."""

    async def analyze(self, request, validation_feedback) -> ProviderAnalysis:
        del request, validation_feedback
        return ProviderAnalysis(
            output={"schemaVersion": "0.2"},
            telemetry=ProviderTelemetry(provider="deepseek", model="test"),
        )


def test_the_live_check_sentence_gets_the_right_period_from_the_fallback_too() -> None:
    service = FinancialAnalysisService(
        RejectedModel(), fallback_provider=DeterministicAnalysisProvider()
    )
    source = document([("p1", PROSE), ("p2", "Operating profit for FY 2025 was $310.")])

    result = asyncio.run(service.analyze(source, slide_count=4))

    assert result.telemetry.fallback_used is True
    revenue = result.analysis["metrics"][0]
    assert (revenue["name"], revenue["displayedValue"], revenue["period"]["label"]) == (
        "Revenue",
        "$1,240",
        "FY 2025",
    )
