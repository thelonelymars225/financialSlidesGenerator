"""Bounded, provider-independent financial-analysis orchestration."""

import asyncio
import math
import os
import re
from collections.abc import Callable, Iterable, Sequence
from json import loads
from pathlib import Path
from time import perf_counter
from typing import Any

from jsonschema import Draft202012Validator

from financial_slides_api.domain.analysis import (
    AnalysisError,
    AnalysisFailureCode,
    AnalysisRequest,
    AnalysisResult,
    AnalysisSourceBlock,
    AnalysisTelemetry,
    ProviderError,
    ProviderFailureCode,
    ProviderTelemetry,
    SourceNumber,
    stated_scale,
    with_stated_scale,
)
from financial_slides_api.domain.presentation import (
    PresentationDensity,
    resolve_density_profile,
    resolve_slide_count,
)
from financial_slides_api.ports.analysis import AnalysisProvider

MAX_FEEDBACK_ERRORS = 20
MAX_ANALYSIS_INPUT_CHARACTERS = 400_000
SCALE_FACTORS = {
    "k": 1_000,
    "thousand": 1_000,
    "m": 1_000_000,
    "million": 1_000_000,
    "bn": 1_000_000_000,
    "billion": 1_000_000_000,
}
_GENERIC_NUMBER = re.compile(
    r"(?<![\w$€£])(?P<open>\()?(?P<number>\d[\d,]*(?:\.\d+)?)(?P<close>\))?(?![\w%])"
)


def _default_contracts_dir() -> Path:
    configured = os.getenv("FINANCIAL_SLIDES_CONTRACTS_DIR")
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[5] / "packages" / "contracts" / "schemas"


def _validator(schema_path: Path) -> Draft202012Validator:
    try:
        schema = loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RuntimeError(f"unable to load contract schema: {schema_path.name}") from error
    return Draft202012Validator(schema)


def _text_numbers(text: str) -> tuple[SourceNumber, ...]:
    numbers: list[SourceNumber] = []
    for line in text.splitlines() or (text,):
        period_match = re.search(r"\bQ[1-4]\s+20\d{2}\b", line, flags=re.IGNORECASE)
        period = period_match.group(0) if period_match else None
        typed: list[tuple[tuple[int, int], SourceNumber]] = []
        for currency in re.finditer(
            r"\$\s*(?P<number>\d[\d,]*(?:\.\d+)?)\s*(?P<scale>billion|million|thousand|bn|m|k)?",
            line,
            flags=re.IGNORECASE,
        ):
            scale_label = (currency.group("scale") or "").lower()
            scale = SCALE_FACTORS.get(scale_label, 1)
            value = float(currency.group("number").replace(",", "")) * scale
            typed.append(
                (
                    currency.span(),
                    SourceNumber(currency.group(0), value, None, "USD", scale, period),
                )
            )
        for percentage in re.finditer(r"(?P<number>\d+(?:\.\d+)?)\s*%", line):
            typed.append(
                (
                    percentage.span(),
                    SourceNumber(
                        percentage.group(0),
                        float(percentage.group("number")) / 100,
                        "%",
                        None,
                        0.01,
                        period,
                    ),
                )
            )
        occupied = [span for span, _ in typed]
        if period_match:
            occupied.append(period_match.span())
        generic: list[tuple[tuple[int, int], SourceNumber]] = []
        for match in _GENERIC_NUMBER.finditer(line):
            if any(start <= match.start() and match.end() <= end for start, end in occupied):
                continue
            displayed = match.group(0)
            value = float(match.group("number").replace(",", ""))
            if match.group("open") and match.group("close"):
                value = -value
            generic.append(
                (match.span(), SourceNumber(displayed, value, None, None, None, period))
            )
        numbers.extend(number for _, number in sorted(typed + generic))
    return tuple(numbers)


def _numeric_values(block: dict[str, Any]) -> tuple[SourceNumber, ...]:
    values: Iterable[dict[str, Any]]
    if block["type"] == "table":
        values = (cell["numericValue"] for cell in block.get("cells", ()) if "numericValue" in cell)
    else:
        values = block.get("numericValues", ())
    structured = tuple(
        SourceNumber(
            displayed_value=value["displayedValue"],
            value=float(value["value"]),
            unit=value.get("unit"),
            currency=value.get("currency"),
            scale_factor=value.get("scaleFactor"),
            period=value.get("period"),
        )
        for value in values
    )
    return structured or _text_numbers(_block_text(block))


def _block_text(block: dict[str, Any]) -> str:
    if block["type"] == "text":
        return block["text"]
    if block["type"] == "table":
        ordered = sorted(block.get("cells", ()), key=lambda cell: (cell["row"], cell["column"]))
        return " | ".join(cell["text"] for cell in ordered if cell["text"])
    return block.get("altText", "")


def build_analysis_request(
    document: dict[str, Any],
    density: PresentationDensity | str = PresentationDensity.BALANCED,
    slide_count: int = 8,
    *,
    max_input_characters: int = MAX_ANALYSIS_INPUT_CHARACTERS,
) -> AnalysisRequest:
    """Keep numeric evidence, nearby context, and narrative within an input budget."""

    profile, constraints = resolve_density_profile(density)

    all_blocks = tuple(
        AnalysisSourceBlock(
            page_number=page["pageNumber"],
            block_id=block["id"],
            block_type=block["type"],
            text=_block_text(block),
            numbers=_numeric_values(block),
        )
        for page in document["pages"]
        for block in sorted(page["blocks"], key=lambda item: item["order"])
    )
    if max_input_characters < 1:
        raise ValueError("max_input_characters must be positive")

    evidence_indexes = {index for index, block in enumerate(all_blocks) if block.numbers}
    evidence_characters = sum(len(all_blocks[index].text) for index in evidence_indexes)
    if evidence_characters > max_input_characters:
        raise AnalysisError(
            AnalysisFailureCode.INPUT_TOO_LARGE,
            "financial evidence exceeds the analysis input limit",
        )

    # Context priority: blocks next to a figure first, then narrative from across the
    # document (management commentary, risks, strategy), taking the first blocks of
    # every page before later blocks of any page so coverage is not front-loaded.
    adjacent_indexes = {
        neighbor
        for index in evidence_indexes
        for neighbor in (index - 1, index + 1)
        if 0 <= neighbor < len(all_blocks)
        and all_blocks[neighbor].page_number == all_blocks[index].page_number
    } - evidence_indexes
    position_in_page: dict[int, int] = {}
    positions: list[int] = []
    for block in all_blocks:
        positions.append(position_in_page.get(block.page_number, 0))
        position_in_page[block.page_number] = positions[-1] + 1
    narrative_indexes = sorted(
        (
            index
            for index, block in enumerate(all_blocks)
            if index not in evidence_indexes
            and index not in adjacent_indexes
            and block.text.strip()
        ),
        key=lambda index: (positions[index], all_blocks[index].page_number, index),
    )

    included_indexes = set(evidence_indexes)
    remaining_context_characters = max_input_characters - evidence_characters
    for index in [*sorted(adjacent_indexes), *narrative_indexes]:
        block_characters = len(all_blocks[index].text)
        if block_characters <= remaining_context_characters:
            included_indexes.add(index)
            remaining_context_characters -= block_characters

    blocks = [all_blocks[index] for index in sorted(included_indexes)]

    return AnalysisRequest(
        document_id=document["documentId"],
        blocks=tuple(blocks),
        requested_slide_count=resolve_slide_count(slide_count),
        density_profile=profile,
        density_constraints=constraints,
    )


def density_analysis_errors(
    analysis: dict[str, Any],
    request: AnalysisRequest,
) -> tuple[str, ...]:
    """Enforce resolved planning limits without weakening grounding validation."""

    constraints = request.density_constraints
    if constraints is None:
        return ()
    errors: list[str] = []
    if len(analysis.get("executiveSummary", ())) > constraints.max_bullets_per_slide:
        errors.append("executiveSummary exceeds the resolved density bullet limit")
    return tuple(errors)


def _close(left: float, right: float) -> bool:
    return math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-9)


def _metric_matches_source(metric: dict[str, Any], number: SourceNumber) -> bool:
    unit = metric["unit"]
    normalized_value = float(metric["normalizedValue"])
    metric_value = float(metric["value"])
    metadata_free = not number.currency and not number.unit and number.scale_factor is None
    if metadata_free:
        if not (_close(metric_value, number.value) or _close(normalized_value, number.value)):
            return False
    elif not _close(normalized_value, number.value):
        return False
    if number.currency and unit["code"] != number.currency:
        return False
    if number.unit and number.unit not in {unit["code"], unit["kind"]}:
        return False
    if number.period and metric["period"]["label"] != number.period:
        return False
    return _close(metric_value * float(unit["scaleFactor"]), normalized_value)


def grounding_errors(
    analysis: dict[str, Any],
    request: AnalysisRequest,
) -> tuple[str, ...]:
    """Validate cross-references, evidence locations, and direct numeric fidelity."""

    errors: list[str] = []
    blocks = {(block.page_number, block.block_id): block for block in request.blocks}
    metric_ids = {metric["id"] for metric in analysis.get("metrics", ())}
    finding_ids = {finding["id"] for finding in analysis.get("findings", ())}

    if analysis.get("sourceDocumentIds") != [request.document_id]:
        errors.append("sourceDocumentIds must contain only the analyzed document")

    def validate_evidence(owner: str, evidence_items: Sequence[dict[str, Any]]) -> None:
        for evidence in evidence_items:
            if evidence.get("documentId") != request.document_id:
                errors.append(f"{owner} references another document")
                continue
            block = blocks.get((evidence.get("pageNumber"), evidence.get("blockId")))
            if block is None:
                errors.append(f"{owner} references a missing source block")
                continue
            quote = evidence.get("quote")
            if quote and " ".join(quote.split()) not in " ".join(block.text.split()):
                errors.append(f"{owner} quote is not present in its source block")

    for metric in analysis.get("metrics", ()):
        owner = f"metric {metric.get('id', '<unknown>')}"
        validate_evidence(owner, metric.get("evidence", ()))
        calculation = metric.get("calculation")
        if calculation:
            missing = set(calculation["operandMetricIds"]) - metric_ids
            if missing:
                errors.append(f"{owner} has missing calculation operands")
            continue
        source_numbers = tuple(
            number
            for evidence in metric.get("evidence", ())
            if evidence.get("documentId") == request.document_id
            for block in (blocks.get((evidence.get("pageNumber"), evidence.get("blockId"))),)
            if block
            for number in block.numbers
        )
        if not any(_metric_matches_source(metric, number) for number in source_numbers):
            errors.append(f"{owner} does not preserve a source numeric value, unit, and period")

    for finding in analysis.get("findings", ()):
        owner = f"finding {finding.get('id', '<unknown>')}"
        validate_evidence(owner, finding.get("evidence", ()))
        if set(finding.get("metricIds", ())) - metric_ids:
            errors.append(f"{owner} references a missing metric")

    for slide in analysis.get("slideIntents", ()):
        owner = f"slide intent {slide.get('id', '<unknown>')}"
        if set(slide.get("metricIds", ())) - metric_ids:
            errors.append(f"{owner} references a missing metric")
        if set(slide.get("findingIds", ())) - finding_ids:
            errors.append(f"{owner} references a missing finding")
    return tuple(errors)


_PER_UNIT = re.compile(r"\bper\b", flags=re.IGNORECASE)


def show_stated_scale(analysis: dict[str, Any], request: AnalysisRequest) -> dict[str, Any]:
    """Add the source's stated scale to unscaled currency amounts, for display only.

    Reports often state "All amounts in millions" once and then write "SAR 350,210".
    The value checks compare the number itself, so only displayedValue changes.
    Per-share and other per-unit figures keep their own wording.
    """

    scale = stated_scale(block.text for block in request.blocks)
    if not scale:
        return analysis
    for metric in analysis.get("metrics", ()):
        unit = metric.get("unit", {})
        if (
            unit.get("kind") == "currency"
            and unit.get("scaleFactor") == 1
            and not _PER_UNIT.search(metric.get("name", ""))
        ):
            metric["displayedValue"] = with_stated_scale(metric["displayedValue"], scale)
    return analysis


def _schema_errors(
    validator: Draft202012Validator,
    value: dict[str, Any],
) -> tuple[str, ...]:
    return tuple(
        f"{'.'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
        for error in sorted(
            validator.iter_errors(value),
            key=lambda item: tuple(str(part) for part in item.absolute_path),
        )
    )


class FinancialAnalysisService:
    def __init__(
        self,
        provider: AnalysisProvider,
        *,
        fallback_provider: AnalysisProvider | None = None,
        contracts_dir: Path | None = None,
        timeout_seconds: float = 30,
        max_repair_attempts: int = 1,
        timer: Callable[[], float] = perf_counter,
    ) -> None:
        if max_repair_attempts not in {0, 1}:
            raise ValueError("max_repair_attempts must be zero or one")
        schemas = contracts_dir or _default_contracts_dir()
        self._source_validator = _validator(schemas / "extracted-document-v0.1.schema.json")
        self._analysis_validator = _validator(schemas / "analysis-v0.2.schema.json")
        self._provider = provider
        self._fallback_provider = fallback_provider
        self._timeout_seconds = timeout_seconds
        self._max_repair_attempts = max_repair_attempts
        self._timer = timer

    async def analyze(
        self,
        document: dict[str, Any],
        *,
        density: PresentationDensity | str = PresentationDensity.BALANCED,
        slide_count: int = 8,
        is_cancelled: Callable[[], bool] = lambda: False,
    ) -> AnalysisResult:
        source_errors = _schema_errors(self._source_validator, document)
        if source_errors:
            raise AnalysisError(
                AnalysisFailureCode.INVALID_SOURCE,
                "source document does not satisfy extracted-document-v0.1",
            )

        request = build_analysis_request(document, density, slide_count)
        feedback: tuple[str, ...] = ()
        totals = ProviderTelemetry(provider="unknown", model="unknown")
        started = self._timer()

        for provider_call in range(1, self._max_repair_attempts + 2):
            if is_cancelled():
                raise AnalysisError(AnalysisFailureCode.CANCELLED, "analysis was cancelled")
            try:
                response = await asyncio.wait_for(
                    self._provider.analyze(request, feedback),
                    timeout=self._timeout_seconds,
                )
            except TimeoutError as error:
                raise AnalysisError(
                    AnalysisFailureCode.TIMEOUT,
                    "analysis provider timed out",
                    retryable=True,
                ) from error
            except ProviderError as error:
                failures = {
                    ProviderFailureCode.AUTHENTICATION: (
                        AnalysisFailureCode.AUTHENTICATION_FAILED,
                        "analysis provider authentication failed",
                    ),
                    ProviderFailureCode.PAYMENT_REQUIRED: (
                        AnalysisFailureCode.PAYMENT_REQUIRED,
                        "analysis provider quota or balance is unavailable",
                    ),
                    ProviderFailureCode.RATE_LIMITED: (
                        AnalysisFailureCode.RATE_LIMITED,
                        "analysis provider rate limit reached",
                    ),
                    ProviderFailureCode.INVALID_REQUEST: (
                        AnalysisFailureCode.INVALID_REQUEST,
                        "analysis provider rejected the request",
                    ),
                    ProviderFailureCode.TIMEOUT: (
                        AnalysisFailureCode.TIMEOUT,
                        "analysis provider timed out",
                    ),
                    ProviderFailureCode.NETWORK: (
                        AnalysisFailureCode.NETWORK_FAILURE,
                        "analysis provider network request failed",
                    ),
                    ProviderFailureCode.INVALID_RESPONSE: (
                        AnalysisFailureCode.INVALID_RESPONSE,
                        "analysis provider returned an invalid response",
                    ),
                    ProviderFailureCode.UNAVAILABLE: (
                        AnalysisFailureCode.PROVIDER_FAILURE,
                        "analysis provider is unavailable",
                    ),
                }
                code, message = failures[error.code]
                raise AnalysisError(code, message, retryable=error.retryable) from error
            except asyncio.CancelledError:
                raise
            except AnalysisError:
                raise
            except Exception as error:
                raise AnalysisError(
                    AnalysisFailureCode.PROVIDER_FAILURE,
                    "analysis provider failed",
                    retryable=True,
                ) from error
            if is_cancelled():
                raise AnalysisError(AnalysisFailureCode.CANCELLED, "analysis was cancelled")

            totals = ProviderTelemetry(
                provider=response.telemetry.provider,
                model=response.telemetry.model,
                input_tokens=totals.input_tokens + response.telemetry.input_tokens,
                output_tokens=totals.output_tokens + response.telemetry.output_tokens,
                external_cost_usd=(totals.external_cost_usd + response.telemetry.external_cost_usd),
            )
            schema_errors = _schema_errors(self._analysis_validator, response.output)
            evidence_errors = () if schema_errors else grounding_errors(response.output, request)
            density_errors = (
                ()
                if schema_errors or evidence_errors
                else density_analysis_errors(response.output, request)
            )
            validation_errors = schema_errors + evidence_errors + density_errors
            if not validation_errors:
                return AnalysisResult(
                    analysis=show_stated_scale(response.output, request),
                    telemetry=AnalysisTelemetry(
                        provider=totals.provider,
                        model=totals.model,
                        duration_ms=(self._timer() - started) * 1000,
                        provider_calls=provider_call,
                        repair_attempts=provider_call - 1,
                        input_tokens=totals.input_tokens,
                        output_tokens=totals.output_tokens,
                        external_cost_usd=totals.external_cost_usd,
                        fallback_used=False,
                    ),
                )
            feedback = validation_errors[:MAX_FEEDBACK_ERRORS]

        if is_cancelled():
            raise AnalysisError(AnalysisFailureCode.CANCELLED, "analysis was cancelled")

        if self._fallback_provider is not None:
            try:
                fallback = await asyncio.wait_for(
                    self._fallback_provider.analyze(request, feedback),
                    timeout=self._timeout_seconds,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                fallback = None
            if fallback is not None:
                fallback_schema_errors = _schema_errors(
                    self._analysis_validator,
                    fallback.output,
                )
                fallback_evidence_errors = (
                    () if fallback_schema_errors else grounding_errors(fallback.output, request)
                )
                fallback_density_errors = (
                    ()
                    if fallback_schema_errors or fallback_evidence_errors
                    else density_analysis_errors(fallback.output, request)
                )
                if (
                    not fallback_schema_errors
                    and not fallback_evidence_errors
                    and not fallback_density_errors
                ):
                    totals = ProviderTelemetry(
                        provider=fallback.telemetry.provider,
                        model=fallback.telemetry.model,
                        input_tokens=totals.input_tokens + fallback.telemetry.input_tokens,
                        output_tokens=totals.output_tokens + fallback.telemetry.output_tokens,
                        external_cost_usd=(
                            totals.external_cost_usd + fallback.telemetry.external_cost_usd
                        ),
                    )
                    return AnalysisResult(
                        analysis=show_stated_scale(fallback.output, request),
                        telemetry=AnalysisTelemetry(
                            provider=totals.provider,
                            model=totals.model,
                            duration_ms=(self._timer() - started) * 1000,
                            provider_calls=self._max_repair_attempts + 2,
                            repair_attempts=self._max_repair_attempts,
                            input_tokens=totals.input_tokens,
                            output_tokens=totals.output_tokens,
                            external_cost_usd=totals.external_cost_usd,
                            fallback_used=True,
                        ),
                    )

        failure_code = (
            AnalysisFailureCode.INVALID_OUTPUT
            if schema_errors or density_errors
            else AnalysisFailureCode.UNGROUNDED_OUTPUT
        )
        raise AnalysisError(
            failure_code,
            "analysis output remained invalid after bounded repair",
            retryable=True,
        )
