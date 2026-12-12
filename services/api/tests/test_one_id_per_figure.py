"""Each figure has one id that findings and slides point to, and one written form."""

import asyncio
from copy import deepcopy

from financial_slides_api.domain.analysis import ProviderAnalysis, ProviderTelemetry
from financial_slides_api.domain.facts import figure_key, one_id_per_figure, shown_value
from financial_slides_api.services.analysis import FinancialAnalysisService
from financial_slides_api.services.generation import build_slide_spec
from test_figure_checks import analysis, document, metric

MILLIONS_SAR = {"kind": "currency", "code": "SAR", "scaleFactor": 1_000_000}
PERCENT = {"kind": "percentage", "code": "%", "scaleFactor": 0.01}


def named(metric_id: str, name: str, **changes) -> dict:
    block_id = changes.pop("block_id", "row")
    displayed = changes.pop("displayed", "SAR 350,210")
    value = changes.pop("value", 350_210)
    built = metric(block_id, displayed, value, **{"unit": MILLIONS_SAR, **changes})
    return {**built, "id": metric_id, "name": name}


def listed_twice() -> dict:
    """Net income as the model lists it from a table row and from the text."""

    table = named("net-income", "Net income")
    text = named("profit", "Profit for the year", block_id="text")
    result = analysis(table, text)
    result["findings"].append(
        {
            "id": "profit-finding",
            "kind": "fact",
            "title": "Profit held",
            "statement": "Profit for the year was SAR 350,210 million.",
            "metricIds": ["profit"],
            "evidence": deepcopy(text["evidence"]),
            "confidence": 0.9,
        }
    )
    result["slideIntents"].append(
        {
            "id": "slide-profit",
            "purpose": "kpi",
            "title": "Profit for the year",
            "findingIds": ["profit-finding"],
            "metricIds": ["profit", "net-income"],
            "preferredVisual": "kpi",
            "priority": 2,
        }
    )
    return result


def test_the_same_amount_unit_and_period_is_one_figure_whatever_its_name() -> None:
    assert figure_key(named("a", "Net income")) == figure_key(named("b", "Profit for the year"))


def test_a_different_period_or_amount_is_a_different_figure() -> None:
    base = named("a", "Net income")

    assert figure_key(base) != figure_key(named("b", "Net income", period="FY 2024"))
    assert figure_key(base) != figure_key(named("c", "Net income", displayed="SAR 1", value=1))


def test_percentages_and_ratios_also_need_the_same_name() -> None:
    margin = named("a", "Gross margin", displayed="25%", value=25, unit=PERCENT)
    growth = named("b", "Revenue growth", displayed="25%", value=25, unit=PERCENT)
    again = named("c", "Gross  Margin", displayed="25%", value=25, unit=PERCENT)

    assert figure_key(margin) != figure_key(growth)
    assert figure_key(margin) == figure_key(again)


def test_a_figure_listed_twice_keeps_the_first_id_and_both_citations() -> None:
    result = one_id_per_figure(listed_twice())

    assert [item["id"] for item in result["metrics"]] == ["net-income"]
    assert [item["blockId"] for item in result["metrics"][0]["evidence"]] == ["row", "text"]


def test_findings_and_slide_plans_point_at_the_kept_id() -> None:
    result = one_id_per_figure(listed_twice())

    assert result["findings"][1]["metricIds"] == ["net-income"]
    assert result["slideIntents"][1]["metricIds"] == ["net-income"]


def test_the_input_is_left_unchanged_and_a_second_pass_changes_nothing() -> None:
    original = listed_twice()
    once = one_id_per_figure(original)

    assert original == listed_twice()
    assert one_id_per_figure(once) == once


def test_a_calculation_never_ends_up_using_one_figure_twice() -> None:
    first = named("net-income", "Net income")
    second = named("profit", "Profit for the year", block_id="text")
    change = {
        **named("change", "Change in profit", displayed="SAR 0", value=0),
        "calculation": {"operation": "difference", "operandMetricIds": ["net-income", "profit"]},
    }

    result = one_id_per_figure(analysis(first, second, change))

    assert {item["id"] for item in result["metrics"]} == {"net-income", "profit", "change"}
    assert result["metrics"][2]["calculation"]["operandMetricIds"] == ["net-income", "profit"]


def test_an_amount_shows_the_scale_it_carries() -> None:
    assert shown_value(named("a", "Net income")) == "SAR 350,210 million"


def test_an_amount_with_no_scale_takes_the_one_the_report_states() -> None:
    plain = named("a", "Net income", unit={"kind": "currency", "code": "SAR", "scaleFactor": 1})

    assert shown_value(plain, "million") == "SAR 350,210 million"
    assert shown_value(plain, None) == "SAR 350,210"


def test_amounts_that_name_a_scale_per_unit_amounts_and_percentages_stay_as_written() -> None:
    usd = {"kind": "currency", "code": "USD", "scaleFactor": 1_000_000}

    assert shown_value(named("a", "Free cash flow", displayed="$2.2m", value=2.2, unit=usd)) == (
        "$2.2m"
    )
    assert shown_value(named("b", "Net income", displayed="SAR 1.2 bn", value=1.2)) == (
        "SAR 1.2 bn"
    )
    per_share = named("c", "Earnings per share", displayed="SAR 1.45", value=1.45)
    assert shown_value(per_share, "million") == "SAR 1.45"
    margin = named("d", "Gross margin", displayed="25%", value=25, unit=PERCENT)
    assert shown_value(margin, "million") == "25%"


def test_a_figure_listed_twice_is_shown_on_one_slide() -> None:
    plan = listed_twice()
    plan["findings"].append(
        {
            "id": "outlook",
            "kind": "opportunity",
            "title": "Outlook",
            "statement": "Management expects steady demand in FY 2026.",
            "metricIds": [],
            "evidence": deepcopy(plan["findings"][0]["evidence"]),
            "confidence": 0.8,
        }
    )

    spec = build_slide_spec(plan, "management-review", 4, density="balanced")

    shown = [
        component["value"]["displayedValue"]
        for slide in spec["slides"]
        for component in slide["components"]
        if component["type"] == "metric"
    ]
    assert shown == ["SAR 350,210"]


class ScriptedModel:
    def __init__(self, output: dict) -> None:
        self.output = output

    async def analyze(self, request, validation_feedback) -> ProviderAnalysis:
        del request, validation_feedback
        return ProviderAnalysis(
            output=deepcopy(self.output),
            telemetry=ProviderTelemetry(provider="deepseek", model="test"),
        )


def test_the_checked_analysis_has_one_id_per_figure_and_shows_its_scale() -> None:
    source = document(
        [("intro", "All amounts are in SAR millions.")],
        [
            ("heading", "Income statement, FY 2025"),
            ("row", "Net income | 350,210"),
            ("text", "Profit for FY 2025 was SAR 350,210 million."),
        ],
    )
    output = listed_twice()
    for item in output["metrics"]:
        item["evidence"][0]["pageNumber"] = 2
    for item in output["findings"]:
        item["evidence"][0]["pageNumber"] = 2
    output["metrics"][0]["displayedValue"] = "350,210"

    result = asyncio.run(
        FinancialAnalysisService(ScriptedModel(output), max_repair_attempts=0).analyze(source)
    )

    assert [item["id"] for item in result.analysis["metrics"]] == ["net-income"]
    assert result.analysis["metrics"][0]["displayedValue"] == "350,210 million"
    assert result.analysis["slideIntents"][1]["metricIds"] == ["net-income"]
