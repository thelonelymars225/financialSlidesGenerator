"""Application orchestration for analysis, slide compilation, and rendering."""

import asyncio
import os
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from functools import lru_cache
from threading import RLock
from typing import Any
from uuid import uuid4

from financial_slides_api.domain.analysis import AnalysisError, AnalysisFailureCode
from financial_slides_api.domain.generation import (
    GenerationConflictError,
    GenerationFailure,
    GenerationJob,
    GenerationNotFoundError,
    GenerationNotReadyError,
    GenerationStatus,
    InsufficientEvidenceError,
    transition,
)
from financial_slides_api.domain.presentation import (
    DensityConstraints,
    PresentationDensity,
    resolve_density_profile,
    resolve_slide_count,
)
from financial_slides_api.infrastructure.audit import MetadataAuditLogger, NullAuditSink
from financial_slides_api.infrastructure.deterministic_analysis import (
    DeterministicAnalysisProvider,
)
from financial_slides_api.infrastructure.hosted_analysis import (
    analysis_timeout_seconds_from_environment,
    analysis_provider_from_environment,
)
from financial_slides_api.infrastructure.node_renderer import (
    NodePresentationRenderer,
    RendererError,
)
from financial_slides_api.ports.analysis import AnalysisProvider
from financial_slides_api.ports.generation import PresentationArtifactRenderer
from financial_slides_api.ports.privacy import AuditSink
from financial_slides_api.services.analysis import FinancialAnalysisService
from financial_slides_api.services.jobs import ExtractionJobService, get_job_service
from financial_slides_api.services.privacy import RetentionPolicy, get_retention_policy

DECK_TITLES = {
    "management-review": "Management Review",
    "board-update": "Board Update",
    "investor-summary": "Investor Summary",
}


def _sources(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            key: value
            for key, value in item.items()
            if key in {"documentId", "pageNumber", "blockId", "quote"}
        }
        for item in evidence
    ]


def _unique_sources(metrics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[tuple[Any, ...], dict[str, Any]] = {}
    for metric in metrics:
        for source in _sources(metric["evidence"]):
            key = (source["documentId"], source["pageNumber"], source["blockId"])
            unique.setdefault(key, source)
    return list(unique.values())


def _value(metric: dict[str, Any]) -> dict[str, Any]:
    return {
        key: metric[key] for key in ("displayedValue", "value", "normalizedValue", "unit", "period")
    }


def _speaker_notes(sources: list[dict[str, Any]], depth: str) -> str:
    citations = (
        f"{source['documentId']} p.{source['pageNumber']}"
        + (f" {source['blockId']}" if depth != "minimal" else "")
        for source in sources
    )
    notes = f"Sources: {'; '.join(citations)}"
    if depth == "rich":
        quotes = [source["quote"] for source in sources if source.get("quote")]
        if quotes:
            notes = f"{notes}\nEvidence: {' | '.join(quotes)[:600]}"
    return notes


def _trend_metrics(metrics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    direct = [metric for metric in metrics if "calculation" not in metric]
    if len(direct) < 2:
        return []
    first = direct[0]
    return [
        metric
        for metric in direct
        if metric["name"] == first["name"] and metric["unit"] == first["unit"]
    ]


def _metric_slide(
    intent: dict[str, Any],
    metric: dict[str, Any],
    constraints: DensityConstraints,
) -> dict[str, Any]:
    sources = _sources(metric["evidence"])
    return {
        "layoutId": "kpi-grid",
        "title": intent["title"],
        "speakerNotes": _speaker_notes(sources, constraints.speaker_notes_depth),
        "components": [
            {
                "id": f"component-{metric['id']}",
                "type": "metric",
                "region": "primary",
                "sources": sources,
                "metricId": metric["id"],
                "label": metric["name"],
                "value": _value(metric),
            }
        ],
    }


def _table_slide(
    intent: dict[str, Any],
    metrics: list[dict[str, Any]],
    constraints: DensityConstraints,
) -> dict[str, Any]:
    metrics = metrics[: constraints.max_table_rows]
    sources = _unique_sources(metrics)
    return {
        "layoutId": "financial-table",
        "title": f"{intent['title']} — data",
        "speakerNotes": _speaker_notes(sources, constraints.speaker_notes_depth),
        "components": [
            {
                "id": f"table-{intent['id']}",
                "type": "table",
                "region": "body",
                "sources": sources,
                "columns": ["Period", metrics[0]["name"]],
                "rows": [
                    [
                        {"kind": "text", "text": metric["period"]["label"]},
                        {"kind": "financial", "value": _value(metric)},
                    ]
                    for metric in metrics
                ],
            }
        ],
    }


def _chart_slide(
    intent: dict[str, Any],
    metrics: list[dict[str, Any]],
    constraints: DensityConstraints,
) -> dict[str, Any]:
    sources = _unique_sources(metrics)
    return {
        "layoutId": "chart",
        "title": f"{intent['title']} — trend",
        "speakerNotes": _speaker_notes(sources, constraints.speaker_notes_depth),
        "components": [
            {
                "id": f"chart-{intent['id']}",
                "type": "chart",
                "region": "primary",
                "sources": sources,
                "chartType": intent["preferredVisual"],
                "categories": [metric["period"]["label"] for metric in metrics],
                "series": [
                    {
                        "id": f"series-{intent['id']}",
                        "name": metrics[0]["name"],
                        "values": [_value(metric) for metric in metrics],
                    }
                ],
            }
        ],
    }


def _figure_key(metric: dict[str, Any]) -> tuple[str, str, float, str | None]:
    """Identify a figure by what a reader sees, not by its id.

    A model can list one figure twice (from a table and from the text that repeats it),
    so two metric ids can still be the same figure on two slides.
    """

    return (
        " ".join(metric["name"].lower().split()),
        metric["period"]["label"],
        round(float(metric["normalizedValue"]), 6),
        metric["unit"].get("code"),
    )


def _latest_metric(metrics: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Prefer a calculated metric, otherwise the most recent reported period."""

    calculated = next((metric for metric in metrics if "calculation" in metric), None)
    if calculated or not metrics:
        return calculated
    return max(metrics, key=lambda metric: metric["period"].get("endDate", ""))


def _with_findings_in_notes(slide: dict[str, Any], statements: list[str]) -> dict[str, Any]:
    if not statements:
        return slide
    findings = "\n".join(f"Finding: {statement}" for statement in statements)
    notes = slide.get("speakerNotes")
    return {**slide, "speakerNotes": f"{findings}\n{notes}" if notes else findings}


# Candidate tiers: the primary slide of every planned intent is kept before any
# drill-down (table, chart), and both before filler slides built from leftover facts.
_PRIMARY, _DRILL_DOWN, _FILLER = 0, 1, 2


def _select_slides(
    candidates: list[tuple[int, dict[str, Any]]],
    slide_count: int,
) -> list[dict[str, Any]]:
    """Keep the strongest distinct slides in narrative order, without padding."""

    content_slots = slide_count - 1
    ranked = sorted(range(len(candidates)), key=lambda index: (candidates[index][0], index))
    kept = sorted(ranked[:content_slots])
    supported = len(candidates) + 1
    if supported < slide_count:
        raise InsufficientEvidenceError(supported, slide_count)
    return [candidates[index][1] for index in kept]


def build_slide_spec(
    analysis: dict[str, Any],
    deck_type: str,
    slide_count: int,
    density: PresentationDensity | str = PresentationDensity.BALANCED,
) -> dict[str, Any]:
    """Map validated analysis to the narrow, approved slide contract."""

    density_profile, constraints = resolve_density_profile(density)
    planning_target = resolve_slide_count(slide_count)

    title_slide: dict[str, Any] = {
        "id": "slide-title",
        "layoutId": "title",
        "title": DECK_TITLES[deck_type],
        "components": [
            {
                "id": "title-summary",
                "type": "text",
                "region": "body",
                "sources": [],
                "text": analysis["executiveSummary"][0],
                "variant": "callout",
            }
        ],
    }
    metrics = {metric["id"]: metric for metric in analysis["metrics"]}
    findings = {finding["id"]: finding for finding in analysis["findings"]}
    candidates: list[tuple[int, dict[str, Any]]] = []
    rendered_metric_ids: set[str] = set()
    shown_figures: set[tuple[str, str, float, str | None]] = set()
    covered_finding_ids: set[str] = set()

    for intent in analysis["slideIntents"]:
        intent_metrics = [
            metrics[metric_id] for metric_id in intent["metricIds"] if metric_id in metrics
        ]
        intent_findings = [
            findings[finding_id] for finding_id in intent["findingIds"] if finding_id in findings
        ]
        metric = _latest_metric(
            [
                candidate
                for candidate in intent_metrics
                if _figure_key(candidate) not in shown_figures
            ]
        )
        if metric:
            primary = _with_findings_in_notes(
                _metric_slide(intent, metric, constraints),
                [finding["statement"] for finding in intent_findings],
            )
            compiled = [(_PRIMARY, primary)]
            rendered_metric_ids.add(metric["id"])
            shown_figures.add(_figure_key(metric))
            covered_finding_ids.update(finding["id"] for finding in intent_findings)
            trend = _trend_metrics(intent_metrics)
            if (
                density_profile is not PresentationDensity.CONCISE
                and len(trend) >= 2
                and intent["preferredVisual"] in {"line", "bar", "waterfall"}
            ):
                compiled.extend(
                    (
                        (_DRILL_DOWN, _table_slide(intent, trend, constraints)),
                        (_DRILL_DOWN, _chart_slide(intent, trend, constraints)),
                    )
                )
        elif intent_findings:
            finding = intent_findings[0]
            covered_finding_ids.add(finding["id"])
            sources = _sources(finding["evidence"])
            compiled = [
                (
                    _PRIMARY,
                    {
                        "layoutId": "insight",
                        "title": intent["title"],
                        "speakerNotes": _speaker_notes(sources, constraints.speaker_notes_depth),
                        "components": [
                            {
                                "id": f"component-{finding['id']}",
                                "type": "insight",
                                "region": "body",
                                "sources": sources,
                                "findingId": finding["id"],
                                "statement": finding["statement"],
                                "emphasis": "neutral",
                            }
                        ],
                    },
                )
            ]
        else:
            continue
        for index, (tier, slide) in enumerate(compiled, start=1):
            suffix = f"-{index}" if len(compiled) > 1 else ""
            candidates.append((tier, {"id": f"slide-{intent['id']}{suffix}", **slide}))

    if not candidates:
        raise InsufficientEvidenceError(1, planning_target)

    for metric in metrics.values():
        if metric["id"] in rendered_metric_ids or _figure_key(metric) in shown_figures:
            continue
        shown_figures.add(_figure_key(metric))
        slide = _metric_slide(
            {"title": f"{metric['name']}, {metric['period']['label']}"},
            metric,
            constraints,
        )
        candidates.append((_FILLER, {"id": f"slide-metric-{metric['id']}", **slide}))

    for finding in findings.values():
        if finding["id"] in covered_finding_ids:
            continue
        sources = _sources(finding["evidence"])
        candidates.append(
            (
                _FILLER,
                {
                    "id": f"slide-finding-{finding['id']}",
                    "layoutId": "insight",
                    "title": finding["title"],
                    "speakerNotes": _speaker_notes(sources, constraints.speaker_notes_depth),
                    "components": [
                        {
                            "id": f"component-finding-{finding['id']}",
                            "type": "insight",
                            "region": "body",
                            "sources": sources,
                            "findingId": finding["id"],
                            "statement": finding["statement"],
                            "emphasis": "neutral",
                        }
                    ],
                },
            )
        )

    # The first summary item is already on the title slide. Summary items carry no
    # evidence of their own, so they are not given citations they do not have.
    for index, summary in enumerate(analysis["executiveSummary"][1:], start=2):
        candidates.append(
            (
                _FILLER,
                {
                    "id": f"slide-summary-{index}",
                    "layoutId": "insight",
                    "title": f"Key takeaway {index - 1}",
                    "components": [
                        {
                            "id": f"component-summary-{index}",
                            "type": "text",
                            "region": "body",
                            "sources": [],
                            "text": summary,
                            "variant": "callout",
                        }
                    ],
                },
            )
        )

    slides = [title_slide, *_select_slides(candidates, planning_target)]
    for order, slide in enumerate(slides, start=1):
        slide["order"] = order
    return {
        "schemaVersion": "0.1",
        "densityContractVersion": "0.2",
        "densityProfile": density_profile.value,
        "densityConstraints": constraints.as_contract(),
        "requestedSlideCount": planning_target,
        "deckId": f"deck-{analysis['analysisId']}",
        "sourceAnalysisId": analysis["analysisId"],
        "sourceDocumentIds": analysis["sourceDocumentIds"],
        "title": DECK_TITLES[deck_type],
        "subtitle": "Source-grounded financial presentation",
        "audience": DECK_TITLES[deck_type],
        "themeId": "theme-corporate-default",
        "slides": slides,
    }


class SlideGenerationService:
    def __init__(
        self,
        extraction: ExtractionJobService,
        analysis: FinancialAnalysisService,
        renderer: PresentationArtifactRenderer,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_attempts: int = 2,
        policy: RetentionPolicy = RetentionPolicy(),
        audit: AuditSink | None = None,
    ) -> None:
        self._extraction = extraction
        self._analysis = analysis
        self._renderer = renderer
        self._clock = clock
        self._max_attempts = max_attempts
        self._policy = policy
        self._audit = audit or NullAuditSink()
        self._jobs: dict[str, GenerationJob] = {}
        self._request_jobs: dict[tuple[str, str, str, str], str] = {}
        self._lock = RLock()

    def start(
        self,
        extraction_job_id: str,
        owner_id: str,
        deck_type: str,
        request_key: str,
        density_profile: PresentationDensity | str = PresentationDensity.BALANCED,
    ) -> GenerationJob:
        self._purge_expired_outputs()
        extraction_job, _ = self._extraction.result(extraction_job_id, owner_id)
        if deck_type != extraction_job.deck_purpose:
            raise GenerationConflictError("deck type must match the extraction request")
        resolved_density, _ = resolve_density_profile(density_profile)
        idempotency_key = (owner_id, extraction_job_id, request_key, resolved_density.value)
        with self._lock:
            existing_id = self._request_jobs.get(idempotency_key)
            if existing_id:
                return self._jobs[existing_id]
        now = self._clock()
        job = GenerationJob(
            id=str(uuid4()),
            extraction_job_id=extraction_job_id,
            owner_id=owner_id,
            deck_type=deck_type,
            slide_count=extraction_job.slide_count,
            density_profile=resolved_density,
            request_key=request_key,
            status=GenerationStatus.QUEUED,
            progress=0,
            attempt_count=0,
            max_attempts=self._max_attempts,
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            existing_id = self._request_jobs.get(idempotency_key)
            if existing_id:
                return self._jobs[existing_id]
            self._jobs[job.id] = job
            self._request_jobs[idempotency_key] = job.id
        return job

    def get(self, job_id: str, owner_id: str) -> GenerationJob:
        self._purge_expired_outputs()
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None or job.owner_id != owner_id:
            raise GenerationNotFoundError("slide-generation job was not found")
        return job

    def _save(self, job: GenerationJob) -> GenerationJob:
        with self._lock:
            self._jobs[job.id] = job
        return job

    async def run(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs[job_id]
            if job.status is not GenerationStatus.QUEUED:
                return
            job = replace(job, attempt_count=job.attempt_count + 1)
            next_status = (
                GenerationStatus.RENDERING if job.slide_spec else GenerationStatus.ANALYZING
            )
            next_progress = 75 if job.slide_spec else 25
            job = transition(job, next_status, next_progress, self._clock())
            self._jobs[job.id] = job
        try:
            slide_spec = job.slide_spec
            if slide_spec is None:
                _, document = self._extraction.result(job.extraction_job_id, job.owner_id)
                analysis = await self._analysis.analyze(
                    document,
                    density=job.density_profile,
                    slide_count=job.slide_count,
                )
                slide_spec = build_slide_spec(
                    analysis.analysis,
                    job.deck_type,
                    job.slide_count,
                    density=job.density_profile,
                )
                job = self._save(
                    transition(
                        replace(
                            job,
                            slide_spec=slide_spec,
                            analysis_telemetry=analysis.telemetry,
                        ),
                        GenerationStatus.RENDERING,
                        75,
                        self._clock(),
                    )
                )
            artifact = await asyncio.to_thread(self._renderer.render, slide_spec)
            self._save(
                replace(
                    job,
                    status=GenerationStatus.SUCCEEDED,
                    progress=100,
                    updated_at=self._clock(),
                    slide_spec=slide_spec,
                    artifact=artifact,
                    failure=None,
                )
            )
        except InsufficientEvidenceError as error:
            self._fail(job, error.code, error.message, False)
        except AnalysisError as error:
            code = (
                InsufficientEvidenceError.code
                if error.code is AnalysisFailureCode.INSUFFICIENT_EVIDENCE
                else f"analysis_{error.code.value}"
            )
            self._fail(job, code, error.message, error.retryable)
        except RendererError as error:
            self._fail(job, "rendering_failed", str(error), error.retryable)
        except (ValueError, KeyError, IndexError):
            self._fail(job, "compilation_failed", "slide compilation failed", False)
        except Exception:
            self._fail(job, "rendering_failed", "presentation rendering failed", True)

    def _fail(self, job: GenerationJob, code: str, message: str, retryable: bool) -> None:
        self._save(
            replace(
                job,
                status=GenerationStatus.FAILED,
                progress=100,
                updated_at=self._clock(),
                failure=GenerationFailure(code, message, retryable),
            )
        )

    def retry(self, job_id: str, owner_id: str) -> GenerationJob:
        job = self.get(job_id, owner_id)
        if (
            job.status is not GenerationStatus.FAILED
            or not job.failure
            or not job.failure.retryable
            or job.attempt_count >= job.max_attempts
        ):
            raise GenerationConflictError("slide-generation job cannot be retried")
        return self._save(
            replace(
                job,
                status=GenerationStatus.QUEUED,
                progress=0,
                updated_at=self._clock(),
                failure=None,
                artifact=None,
            )
        )

    def result(self, job_id: str, owner_id: str) -> GenerationJob:
        job = self.get(job_id, owner_id)
        if job.status is not GenerationStatus.SUCCEEDED or not job.slide_spec:
            raise GenerationNotReadyError("slide-generation result is not available")
        return job

    def artifact(self, job_id: str, owner_id: str) -> bytes:
        job = self.result(job_id, owner_id)
        if not job.artifact:
            raise GenerationNotReadyError("PowerPoint artifact is not available")
        return job.artifact

    def delete_output(self, job_id: str, owner_id: str) -> int:
        job = self.get(job_id, owner_id)
        if job.status not in {GenerationStatus.SUCCEEDED, GenerationStatus.FAILED}:
            raise GenerationConflictError(
                "slide-generation output cannot be deleted while processing"
            )
        deleted = int(job.slide_spec is not None) + int(job.artifact is not None)
        self._save(
            replace(
                job,
                updated_at=self._clock(),
                slide_spec=None,
                artifact=None,
            )
        )
        self._audit.record(
            "generation_output_deleted",
            job.id,
            owner_id,
            deleted_count=deleted,
        )
        return deleted

    def _purge_expired_outputs(self) -> int:
        cutoff = self._policy.artifact_cutoff(self._clock())
        expired: list[GenerationJob] = []
        with self._lock:
            for job in self._jobs.values():
                if (
                    job.status in {GenerationStatus.SUCCEEDED, GenerationStatus.FAILED}
                    and job.updated_at <= cutoff
                    and (job.slide_spec is not None or job.artifact is not None)
                ):
                    expired.append(job)
            for job in expired:
                self._jobs[job.id] = replace(job, slide_spec=None, artifact=None)
        for job in expired:
            self._audit.record(
                "generation_output_expired",
                job.id,
                None,
                deleted_count=int(job.slide_spec is not None) + int(job.artifact is not None),
            )
        return len(expired)


def _analysis_provider_for_generation(
    environment: Mapping[str, str] = os.environ,
) -> AnalysisProvider:
    production = environment.get("APP_ENV", "development").strip().lower() == "production"
    configured_provider = environment.get("MODEL_PROVIDER", "deterministic").strip().lower()
    if production and configured_provider in {"", "deterministic"}:
        raise RuntimeError("production requires a hosted MODEL_PROVIDER")
    try:
        return analysis_provider_from_environment(environment)
    except RuntimeError as error:
        if (
            not production
            and configured_provider in {"deepseek", "openai-compatible"}
            and str(error).startswith("MODEL_DATA_RETENTION_DISABLED")
        ):
            return DeterministicAnalysisProvider()
        raise


@lru_cache(maxsize=1)
def get_generation_service() -> SlideGenerationService:
    provider = _analysis_provider_for_generation()
    production = os.environ.get("APP_ENV", "development").strip().lower() == "production"
    return SlideGenerationService(
        get_job_service(),
        FinancialAnalysisService(
            provider,
            fallback_provider=(
                None
                if production or getattr(provider, "name", None) == "deterministic"
                else DeterministicAnalysisProvider()
            ),
            timeout_seconds=analysis_timeout_seconds_from_environment(),
        ),
        NodePresentationRenderer(),
        policy=get_retention_policy(),
        audit=MetadataAuditLogger(),
    )
