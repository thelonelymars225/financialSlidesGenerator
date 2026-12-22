"""Run short excerpts of public company reports through the real pipeline.

Each file in services/api/public-reports holds excerpts from one report, the figures a
careful reader would take from them, a correct model answer, and wrong answers. The
checks here say, in plain words, where the app disagrees. The API tests run them in CI,
and `python -m financial_slides_api.public_reports` prints the same report locally.
"""

import asyncio
import json
import math
import sys
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from financial_slides_api.domain.analysis import AnalysisError
from financial_slides_api.domain.facts import figure_key
from financial_slides_api.infrastructure.deterministic_analysis import (
    DeterministicAnalysisProvider,
)
from financial_slides_api.services.analysis import (
    FinancialAnalysisService,
    build_analysis_request,
    grounding_errors,
)
from financial_slides_api.services.generation import build_slide_spec

REPORTS_DIR = Path(__file__).resolve().parents[2] / "public-reports"


@dataclass(frozen=True)
class PublicReport:
    id: str
    data: dict[str, Any]

    @property
    def document_id(self) -> str:
        return f"report-{self.id}"


def load_reports(directory: Path = REPORTS_DIR) -> list[PublicReport]:
    return [
        PublicReport(path.stem, json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(directory.glob("*.json"))
    ]


def _block(item: dict[str, Any], order: int, page: int, source_id: str) -> dict[str, Any]:
    base = {
        "id": item["id"],
        "order": order,
        "source": {"sourceId": source_id, "pageNumber": page, "sectionPath": ["Report"]},
        "confidence": 1,
        "extraction": {"method": "pasted_text"},
        "warnings": [],
    }
    if "table" not in item:
        return {**base, "type": "text", "text": item["text"]}
    rows = item["table"]
    return {
        **base,
        "type": "table",
        "rowCount": len(rows),
        "columnCount": max(len(row) for row in rows),
        "cells": [
            {
                "row": row_index,
                "column": column_index,
                "rowSpan": 1,
                "columnSpan": 1,
                "text": text,
                "source": base["source"],
                "confidence": 1,
            }
            for row_index, row in enumerate(rows)
            for column_index, text in enumerate(row)
        ],
    }


def document(report: PublicReport) -> dict[str, Any]:
    """The report's excerpts as an extracted document, before any figures are read."""

    source_id = f"source-{report.id}"
    return {
        "schemaVersion": "0.1",
        "documentId": report.document_id,
        "source": {"sourceId": source_id, "inputType": "text", "mediaType": "text/plain"},
        "pages": [
            {
                "pageNumber": number,
                "width": 612,
                "height": 792,
                "coordinateUnit": "pt",
                "blocks": [
                    _block(item, order, number, source_id) for order, item in enumerate(page)
                ],
            }
            for number, page in enumerate(report.data["pages"], start=1)
        ],
        "warnings": [],
    }


def _pages(report: PublicReport) -> dict[str, int]:
    return {
        item["id"]: number
        for number, page in enumerate(report.data["pages"], start=1)
        for item in page
    }


def reading_problems(report: PublicReport) -> list[str]:
    """Figures the extraction step reads differently from a careful reader."""

    request = build_analysis_request(document(report))
    read = {block.block_id: block.numbers for block in request.blocks}
    problems: list[str] = []
    for expected in report.data["expectedReadings"]:
        where = f"{expected['displayed']} in {expected['block']}"
        found = [
            number
            for number in read.get(expected["block"], ())
            if number.displayed_value == expected["displayed"]
        ]
        if not found:
            problems.append(f"{where}: not read as a figure")
            continue
        number = found[0]
        if number.period != expected.get("period"):
            problems.append(f"{where}: period {number.period!r}, expected {expected.get('period')!r}")
        if "currency" in expected and number.currency != expected["currency"]:
            problems.append(f"{where}: currency {number.currency!r}, expected {expected['currency']!r}")
        if "scale" in expected and not math.isclose(number.scale_factor or 1, expected["scale"]):
            problems.append(f"{where}: scale {number.scale_factor!r}, expected {expected['scale']!r}")
    return problems


def _metric(report: PublicReport, answer: dict[str, Any]) -> dict[str, Any]:
    label = answer["period"]
    year = next((part[-4:] for part in label.split() if part[-4:].isdigit()), "2025")
    return {
        "id": answer["id"],
        "name": answer["name"],
        "displayedValue": answer["displayed"],
        "value": answer["value"],
        "normalizedValue": answer["value"] * answer["unit"]["scaleFactor"],
        "unit": answer["unit"],
        "period": {
            "type": "year",
            "label": label,
            "startDate": f"{year}-01-01",
            "endDate": f"{year}-12-31",
        },
        "evidence": [
            {
                "documentId": report.document_id,
                "pageNumber": _pages(report)[answer["block"]],
                "blockId": answer["block"],
            }
        ],
        "confidence": 0.9,
    }


def model_answer(report: PublicReport, answers: list[dict[str, Any]] | None = None) -> dict:
    metrics = [_metric(report, answer) for answer in answers or report.data["modelAnswer"]]
    return {
        "schemaVersion": "0.2",
        "analysisId": f"analysis-{report.id}",
        "sourceDocumentIds": [report.document_id],
        "executiveSummary": [f"Figures from {report.data['company']}."],
        "metrics": metrics,
        "findings": [
            {
                "id": f"finding-{metric['id']}",
                "kind": "fact",
                "title": metric["name"],
                "statement": f"{metric['name']} was {metric['displayedValue']}.",
                "metricIds": [metric["id"]],
                "evidence": deepcopy(metric["evidence"]),
                "confidence": 0.9,
            }
            for metric in metrics
        ],
        "slideIntents": [
            {
                "id": f"slide-{metric['id']}",
                "purpose": "kpi",
                "title": metric["name"],
                "findingIds": [f"finding-{metric['id']}"],
                "metricIds": [metric["id"]],
                "preferredVisual": "kpi",
                "priority": 1,
            }
            for metric in metrics
        ],
    }


def answer_problems(report: PublicReport) -> list[str]:
    """A correct answer the checks reject, or a wrong one they let through."""

    request = build_analysis_request(document(report))
    problems = [
        f"correct answer rejected: {error}"
        for error in grounding_errors(model_answer(report), request)
    ]
    for wrong in report.data.get("wrongAnswers", ()):
        answers = deepcopy(report.data["modelAnswer"])
        target = next(answer for answer in answers if answer["id"] == wrong["metric"])
        target.update(wrong["change"])
        errors = grounding_errors(model_answer(report, answers), request)
        if not any(wrong["error"] in error for error in errors):
            problems.append(f"wrong answer accepted ({wrong['why']}): {list(errors)}")
    return problems


def deck_problems(report: PublicReport) -> list[str]:
    """Repeated slides or figures, and missing scales, in the fallback deck."""

    settings = report.data.get("fallbackDeck")
    if not settings:
        return []
    slides = settings["slides"]
    service = FinancialAnalysisService(DeterministicAnalysisProvider())
    try:
        result = asyncio.run(service.analyze(document(report), slide_count=slides))
        spec = build_slide_spec(result.analysis, "management-review", slides)
    except AnalysisError as error:
        return [f"fallback deck failed: {error.code.value}: {error.message}"]
    problems: list[str] = []
    titles = [slide["title"] for slide in spec["slides"]]
    problems += [f"slide title repeated: {title!r}" for title in sorted(set(titles)) if titles.count(title) > 1]
    metrics = {metric["id"]: metric for metric in result.analysis["metrics"]}
    shown = [
        metrics[component["metricId"]]
        for slide in spec["slides"]
        for component in slide["components"]
        if component["type"] == "metric" and component["metricId"] in metrics
    ]
    keys = [figure_key(metric) for metric in shown]
    problems += [
        f"figure shown twice: {metric['displayedValue']} ({metric['period']['label']})"
        for index, metric in enumerate(shown)
        if keys.index(keys[index]) != index
    ]
    for metric in shown:
        scale = metric["unit"]["scaleFactor"]
        named = any(
            word in metric["displayedValue"].lower()
            for word in ("thousand", "million", "billion", "bn", "mn", "m", "b", "k")
        )
        if metric["unit"]["kind"] == "currency" and scale > 1 and not named:
            problems.append(f"scale missing from {metric['displayedValue']}")
    return problems


CHECKS: dict[str, Callable[[PublicReport], list[str]]] = {
    "reading": reading_problems,
    "answers": answer_problems,
    "deck": deck_problems,
}


def main() -> int:
    failed = 0
    for report in load_reports():
        for name, check in CHECKS.items():
            problems = check(report)
            failed += bool(problems)
            status = "ok" if not problems else f"{len(problems)} problem(s)"
            print(f"{report.id} {name}: {status}")
            for problem in problems:
                print(f"  - {problem}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
