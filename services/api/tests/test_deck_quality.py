"""Regression tests for thin, repetitive decks.

These tests describe general deck-quality properties rather than one company's
narrative: a requested slide count must never be reached by cloning slides, figures
must keep their labels, and citations should follow the evidence the analysis used.
"""

import asyncio
import json
import re
from copy import deepcopy
from pathlib import Path

import pytest

from financial_slides_api.domain.analysis import (
    AnalysisError,
    AnalysisFailureCode,
    ProviderAnalysis,
    ProviderTelemetry,
)
from financial_slides_api.domain.jobs import CreateJobCommand
from financial_slides_api.infrastructure.deterministic_analysis import (
    DeterministicAnalysisProvider,
)
from financial_slides_api.infrastructure.sqlite_jobs import SQLiteJobStore
from financial_slides_api.services.analysis import (
    FinancialAnalysisService,
    build_analysis_request,
)
from financial_slides_api.services.generation import SlideGenerationService, build_slide_spec
from financial_slides_api.services.jobs import ExtractionJobService
from financial_slides_api.worker import ExtractionJobWorker

ROOT = Path(__file__).resolve().parents[3]
ANALYSIS_EXAMPLE = ROOT / "packages/contracts/examples/analysis-v0.2.json"
TEXT_EXAMPLE = ROOT / "packages/contracts/examples/extracted-document-text-v0.1.json"

GENERIC_LABELS = {"reported value", "value", "amount", "figure", "number", "total"}
_COPY_SUFFIX = re.compile(r"\s+—\s+(detail|copy)(\s+\d+)?$", flags=re.IGNORECASE)


def _normalized_title(title: str) -> str:
    return _COPY_SUFFIX.sub("", " ".join(title.lower().split()))


def _component_body(component: dict) -> str:
    body = {key: value for key, value in component.items() if key not in {"id", "sources"}}
    return json.dumps(body, sort_keys=True)


def deck_quality_issues(spec: dict, analysis: dict) -> list[str]:
    """Return the general reasons a deck reads as padded or low-information."""

    issues: list[str] = []
    content = spec["slides"][1:]

    titles = [_normalized_title(slide["title"]) for slide in content]
    repeated_titles = sorted({title for title in titles if titles.count(title) > 1})
    if repeated_titles:
        issues.append(f"repeated titles: {repeated_titles}")

    bodies = [
        tuple(_component_body(component) for component in slide["components"])
        for slide in content
    ]
    if len(set(bodies)) < len(bodies):
        issues.append("repeated slide bodies")

    for slide in content:
        for component in slide["components"]:
            if component["type"] != "metric":
                continue
            label = " ".join(component["label"].lower().split())
            if label in GENERIC_LABELS or re.fullmatch(r"[\d\s.,%$()-]+", label):
                issues.append(f"figure without context on slide {slide['order']}")

    evidence_pages = {
        evidence["pageNumber"]
        for item in [*analysis["metrics"], *analysis["findings"]]
        for evidence in item["evidence"]
    }
    cited_pages = {
        source["pageNumber"]
        for slide in content
        for component in slide["components"]
        for source in component["sources"]
    }
    if len(evidence_pages) > 1 and len(cited_pages) <= 1:
        issues.append("citations bunched on one page although evidence spans several")
    return issues


def _metric(metric_id: str, name: str, quarter: int, value: float, page: int) -> dict:
    return {
        "id": metric_id,
        "name": name,
        "displayedValue": f"${value}m",
        "value": value,
        "normalizedValue": value * 1_000_000,
        "unit": {"kind": "currency", "code": "USD", "scaleFactor": 1_000_000},
        "period": {
            "type": "quarter",
            "label": f"Q{quarter} 2026",
            "startDate": f"2026-{(quarter - 1) * 3 + 1:02d}-01",
            "endDate": f"2026-{quarter * 3:02d}-{30 if quarter == 2 else 31}",
        },
        "evidence": [
            {
                "documentId": "document-rich",
                "pageNumber": page,
                "blockId": f"table-{page}",
                "quote": f"{name} Q{quarter} 2026 ${value}m",
            }
        ],
        "confidence": 1,
    }


def rich_analysis() -> dict:
    """A synthetic multi-page analysis with distinct themes, findings, and pages."""

    themes = [
        ("revenue", "Revenue", "Revenue grew on higher volumes", 10.0, 12.4),
        ("opex", "Operating expenses", "Operating costs held flat", 4.1, 4.2),
        ("capex", "Capital expenditure", "Investment stepped up", 1.5, 2.3),
        ("fcf", "Free cash flow", "Cash generation improved", 2.2, 3.0),
        ("debt", "Net debt", "Leverage fell", 8.0, 7.1),
    ]
    metrics, findings, intents = [], [], []
    for page, (key, name, message, q1, q2) in enumerate(themes, start=1):
        metrics.extend(
            [
                _metric(f"{key}-q1-2026", name, 1, q1, page),
                _metric(f"{key}-q2-2026", name, 2, q2, page),
            ]
        )
        findings.append(
            {
                "id": f"finding-{key}",
                "kind": "trend",
                "title": message,
                "statement": f"{name} moved from ${q1}m in Q1 2026 to ${q2}m in Q2 2026.",
                "metricIds": [f"{key}-q1-2026", f"{key}-q2-2026"],
                "evidence": [
                    {
                        "documentId": "document-rich",
                        "pageNumber": page,
                        "blockId": f"table-{page}",
                    }
                ],
                "confidence": 1,
            }
        )
        intents.append(
            {
                "id": f"slide-{key}",
                "purpose": "trend",
                "title": message,
                "findingIds": [f"finding-{key}"],
                "metricIds": [f"{key}-q1-2026", f"{key}-q2-2026"],
                "preferredVisual": "bar",
                "priority": page,
            }
        )
    return {
        "schemaVersion": "0.2",
        "analysisId": "analysis-rich",
        "sourceDocumentIds": ["document-rich"],
        "executiveSummary": [
            "Revenue and cash generation improved in Q2 2026.",
            "Leverage fell while operating costs held flat.",
        ],
        "metrics": metrics,
        "findings": findings,
        "slideIntents": intents,
    }


def padded_deck() -> dict:
    """The known-bad shape: one fact cloned into '— detail N' slides."""

    spec = build_slide_spec(rich_analysis(), "management-review", 4, density="concise")
    source = spec["slides"][1]
    for copy_number in range(1, 4):
        copied = deepcopy(source)
        copied["title"] = f"{source['title']} — detail {copy_number}"
        spec["slides"].append(copied)
    return spec


def test_quality_check_flags_the_known_bad_padded_shape() -> None:
    analysis = rich_analysis()
    issues = deck_quality_issues(padded_deck(), analysis)

    assert any(issue.startswith("repeated titles") for issue in issues)
    assert "repeated slide bodies" in issues


def test_quality_check_flags_context_free_figures_and_bunched_citations() -> None:
    analysis = rich_analysis()
    spec = build_slide_spec(analysis, "management-review", 4, density="concise")
    for slide in spec["slides"][1:]:
        for component in slide["components"]:
            if component["type"] == "metric":
                component["label"] = "Reported value"
            for source in component["sources"]:
                source["pageNumber"] = 1

    issues = deck_quality_issues(spec, analysis)

    assert any(issue.startswith("figure without context") for issue in issues)
    assert "citations bunched on one page although evidence spans several" in issues


@pytest.mark.parametrize("density", ["concise", "balanced", "detailed"])
@pytest.mark.parametrize("requested_count", [4, 6, 8, 10])
def test_rich_analysis_fills_the_requested_count_with_distinct_slides(
    density: str,
    requested_count: int,
) -> None:
    analysis = rich_analysis()

    spec = build_slide_spec(analysis, "management-review", requested_count, density=density)

    assert len(spec["slides"]) == requested_count
    assert [slide["order"] for slide in spec["slides"]] == list(range(1, requested_count + 1))
    assert deck_quality_issues(spec, analysis) == []


def test_rich_analysis_covers_every_theme_before_drill_down_slides() -> None:
    analysis = rich_analysis()

    spec = build_slide_spec(analysis, "management-review", 8, density="balanced")

    cited_pages = {
        source["pageNumber"]
        for slide in spec["slides"]
        for component in slide["components"]
        for source in component["sources"]
    }
    assert cited_pages == {1, 2, 3, 4, 5}


def test_intent_findings_enrich_their_slide_instead_of_repeating_it() -> None:
    analysis = rich_analysis()

    spec = build_slide_spec(analysis, "management-review", 6, density="concise")

    revenue_slide = next(slide for slide in spec["slides"] if slide["id"] == "slide-slide-revenue")
    assert "Revenue moved from $10.0m in Q1 2026 to $12.4m in Q2 2026." in (
        revenue_slide["speakerNotes"]
    )
    statements = [
        component.get("statement")
        for slide in spec["slides"]
        for component in slide["components"]
    ]
    assert "Revenue moved from $10.0m in Q1 2026 to $12.4m in Q2 2026." not in statements


def test_title_summary_is_not_repeated_as_a_content_slide() -> None:
    analysis = rich_analysis()

    spec = build_slide_spec(analysis, "management-review", 10, density="concise")

    first_summary = analysis["executiveSummary"][0]
    texts = [
        component.get("text")
        for slide in spec["slides"][1:]
        for component in slide["components"]
    ]
    assert first_summary not in texts


# --- Deterministic fallback -------------------------------------------------


def _document(*pages: list[dict]) -> dict:
    document = json.loads(TEXT_EXAMPLE.read_text(encoding="utf-8"))
    template = document["pages"][0]
    document["pages"] = []
    for page_number, blocks in enumerate(pages, start=1):
        page = deepcopy(template)
        page["pageNumber"] = page_number
        page["blocks"] = []
        for order, (block_id, text) in enumerate(blocks):
            page["blocks"].append(
                {
                    "id": block_id,
                    "type": "text",
                    "order": order,
                    "text": text,
                    "source": {
                        "sourceId": "source-text-001",
                        "pageNumber": page_number,
                        "sectionPath": ["Pasted input"],
                    },
                    "confidence": 1,
                    "extraction": {"method": "pasted_text"},
                    "warnings": [],
                }
            )
        document["pages"].append(page)
    return document


def _deterministic(document: dict, slide_count: int = 8) -> dict:
    service = FinancialAnalysisService(DeterministicAnalysisProvider())
    return asyncio.run(service.analyze(document, slide_count=slide_count)).analysis


def test_fallback_uses_several_labelled_facts_across_pages() -> None:
    document = _document(
        [("p1-text", "Revenue increased to $12.4 million in Q2 2026.")],
        [("p2-text", "Operating margin was 18.5% in Q2 2026.")],
        [
            ("p3-heading", "Free cash flow"),
            ("p3-table", "Q1 2026 | $2.2m\nQ2 2026 | $3.0m"),
        ],
    )

    analysis = _deterministic(document)

    labelled = {
        (metric["name"], metric["period"]["label"], metric["displayedValue"])
        for metric in analysis["metrics"]
    }
    assert ("Revenue", "Q2 2026", "$12.4 million") in labelled
    assert ("Operating margin", "Q2 2026", "18.5%") in labelled
    assert ("Free cash flow", "Q1 2026", "$2.2m") in labelled
    assert ("Free cash flow", "Q2 2026", "$3.0m") in labelled
    assert not any(metric["name"] == "Reported value" for metric in analysis["metrics"])
    assert {metric["evidence"][0]["pageNumber"] for metric in analysis["metrics"]} == {1, 2, 3}
    titles = [intent["title"] for intent in analysis["slideIntents"]]
    assert len(titles) == len(set(titles))


def test_fallback_does_not_invent_a_period_for_undated_figures() -> None:
    document = _document(
        [
            ("dated", "Revenue reached $12.4 million in FY2025."),
            ("undated", "Backlog stood at $40 million."),
        ]
    )

    analysis = _deterministic(document)

    periods = {metric["name"]: metric["period"]["label"] for metric in analysis["metrics"]}
    assert periods == {"Revenue": "FY2025"}


def test_fallback_with_no_labelled_facts_fails_instead_of_padding() -> None:
    document = _document([("bare", "$12.4 million")])

    with pytest.raises(AnalysisError) as failure:
        _deterministic(document)

    assert failure.value.code is AnalysisFailureCode.INSUFFICIENT_EVIDENCE
    assert failure.value.retryable is False


def test_fallback_keeps_no_more_facts_than_the_deck_can_show() -> None:
    lines = [f"Segment {index} revenue was ${index}.0m in Q2 2026." for index in range(1, 15)]
    document = _document([("many", "\n".join(lines))])

    analysis = _deterministic(document, slide_count=6)

    assert len(analysis["slideIntents"]) == 5
    assert len(analysis["metrics"]) == 5


def test_fallback_stays_valid_when_it_has_more_facts_than_priority_levels() -> None:
    lines = [f"Segment {index} revenue was ${index}.0m in Q2 2026." for index in range(1, 15)]
    document = _document([("many", "\n".join(lines))])

    analysis = _deterministic(document, slide_count=10)

    assert len(analysis["slideIntents"]) == 9
    assert max(intent["priority"] for intent in analysis["slideIntents"]) == 5


# --- Analysis input ----------------------------------------------------------


def test_analysis_request_keeps_narrative_only_pages_within_budget() -> None:
    document = _document(
        [("p1-metric", "Revenue was $12.4m in Q2 2026")],
        [("p2-risk", "Management expects lower demand in Asia during 2027.")],
        [("p3-strategy", "The group will expand its renewables portfolio.")],
    )

    request = build_analysis_request(document)

    assert [block.block_id for block in request.blocks] == [
        "p1-metric",
        "p2-risk",
        "p3-strategy",
    ]


def test_adjacent_context_comes_before_other_narrative_when_budget_is_tight() -> None:
    document = _document(
        [("p1-metric", "Revenue was $12.4m"), ("p1-a", "a" * 40), ("p1-b", "b" * 40)],
        [("p2-a", "c" * 40), ("p2-b", "d" * 40)],
    )

    request = build_analysis_request(document, max_input_characters=18 + 40 * 3)

    assert [block.block_id for block in request.blocks] == [
        "p1-metric",
        "p1-a",
        "p2-a",
        "p2-b",
    ]


def test_narrative_context_prefers_first_blocks_of_each_page() -> None:
    document = _document(
        [("p1-metric", "Revenue was $12.4m"), ("p1-a", "a" * 40)],
        [("p2-a", "c" * 40), ("p2-b", "d" * 40)],
        [("p3-a", "e" * 40)],
    )

    request = build_analysis_request(document, max_input_characters=18 + 40 * 3)

    assert [block.block_id for block in request.blocks] == [
        "p1-metric",
        "p1-a",
        "p2-a",
        "p3-a",
    ]


# --- Generation job ----------------------------------------------------------


class _RecordingRenderer:
    def __init__(self) -> None:
        self.calls = 0

    def render(self, slide_spec: dict) -> bytes:
        self.calls += 1
        return b"PK\x03\x04test-presentation"


class _SparseProvider:
    async def analyze(self, request, validation_feedback) -> ProviderAnalysis:
        del validation_feedback
        output = json.loads(ANALYSIS_EXAMPLE.read_text(encoding="utf-8"))
        output["sourceDocumentIds"] = [request.document_id]
        block = request.blocks[0]
        evidence = [
            {
                "documentId": request.document_id,
                "pageNumber": block.page_number,
                "blockId": block.block_id,
            }
        ]
        output["metrics"] = [{**output["metrics"][1], "evidence": evidence}]
        output["findings"] = [
            {
                **output["findings"][0],
                "metricIds": [output["metrics"][0]["id"]],
                "evidence": evidence,
            }
        ]
        output["slideIntents"][0]["metricIds"] = [output["metrics"][0]["id"]]
        return ProviderAnalysis(
            output=output,
            telemetry=ProviderTelemetry(provider="scripted", model="sparse"),
        )


def test_generation_job_fails_with_a_clear_not_enough_evidence_reason(tmp_path) -> None:
    store = SQLiteJobStore(tmp_path / "jobs.sqlite3")
    extraction = ExtractionJobService(store, store, store)
    source = extraction.create(
        CreateJobCommand(
            owner_id="quality-owner",
            input_mode="text",
            source_text="Q2 2026 revenue reached $12.4 million.",
            file_name=None,
            file_data=None,
            declared_media_type=None,
            deck_purpose="management-review",
            slide_count=8,
            request_key="sparse-source",
        )
    )
    assert ExtractionJobWorker(store).run_available() == 1
    renderer = _RecordingRenderer()
    service = SlideGenerationService(
        extraction,
        FinancialAnalysisService(_SparseProvider()),
        renderer,
    )
    job = service.start(source.id, source.owner_id, "management-review", "sparse")

    asyncio.run(service.run(job.id))

    failed = service.get(job.id, source.owner_id)
    assert failed.status.value == "failed"
    assert failed.failure is not None
    assert failed.failure.code == "insufficient_evidence"
    assert failed.failure.retryable is False
    assert "8" in failed.failure.message
    assert renderer.calls == 0


def test_fallback_keeps_headline_figures_from_report_prose() -> None:
    # Wording taken from a public results release: comparisons, wrapped lines, side
    # figures and targets must not become slides of their own.
    document = _document(
        [
            (
                "p1-a",
                "Revenue for the fourth quarter of 2025 was $111.0 million, compared to "
                "$114.3 million for the fourth quarter of 2024.",
            ),
            ("p1-b", "to $11.7 million for the third quarter of 2025, mainly due to projects."),
        ],
        [
            (
                "p2-a",
                "Capital investment was $52.2 million in 2025, in line with guidance and "
                "$1.0 million lower.",
            ),
            ("p2-b", "Sales gas capacity will rise 80% by 2030."),
        ],
    )

    analysis = _deterministic(document)

    assert [
        (metric["name"], metric["period"]["label"], metric["displayedValue"])
        for metric in analysis["metrics"]
    ] == [("Revenue", "Q4 2025", "$111.0 million"), ("Capital investment", "2025", "$52.2 million")]
