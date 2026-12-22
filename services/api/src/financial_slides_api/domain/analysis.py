"""Immutable financial-analysis models and typed failures."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from financial_slides_api.domain.presentation import (
    DensityConstraints,
    PresentationDensity,
)


# "All amounts in millions", "All amounts in SAR billion", "amounts are stated in USD
# thousands"
_SCALE_STATEMENT = re.compile(
    r"\bamounts?\s+(?:are\s+)?(?:stated\s+|presented\s+|expressed\s+)?in\s+"
    r"(?:[A-Z]{3}\s+|US\$\s*)?(thousands?|millions?|billions?)\b",
    flags=re.IGNORECASE,
)
_SCALES = {
    "thousands": "thousand",
    "thousand": "thousand",
    "millions": "million",
    "million": "million",
    "billions": "billion",
    "billion": "billion",
}
_SCALE_WORD = re.compile(
    r"\b(?:thousands?|millions?|billions?|trillions?|bn|mn|mm|m|k)\b", flags=re.IGNORECASE
)


def is_scale_statement(text: str) -> bool:
    return bool(_SCALE_STATEMENT.search(text))


def stated_scale(texts: Iterable[str]) -> str | None:
    """Return the one scale a source states for its amounts ("All amounts in millions")."""

    stated = {match.lower() for text in texts for match in _SCALE_STATEMENT.findall(text)}
    return _SCALES[stated.pop()] if len(stated) == 1 else None


def with_stated_scale(displayed: str, scale: str | None) -> str:
    """Show the document's stated scale beside a currency amount that carries none.

    "SAR 416,290" in a report whose amounts are in millions is shown as
    "SAR 416,290 million", so it is not read as 416 thousand.
    """

    if not scale or _SCALE_WORD.search(displayed):
        return displayed
    return f"{displayed} {scale}"


class AnalysisFailureCode(StrEnum):
    INVALID_SOURCE = "invalid_source"
    PROVIDER_FAILURE = "provider_failure"
    AUTHENTICATION_FAILED = "authentication_failed"
    PAYMENT_REQUIRED = "payment_required"
    RATE_LIMITED = "rate_limited"
    INVALID_REQUEST = "invalid_request"
    NETWORK_FAILURE = "network_failure"
    INVALID_RESPONSE = "invalid_response"
    INPUT_TOO_LARGE = "input_too_large"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INVALID_OUTPUT = "invalid_output"
    UNGROUNDED_OUTPUT = "ungrounded_output"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


class AnalysisError(Exception):
    """A safe failure that controllers and workers can expose without provider details."""

    def __init__(
        self,
        code: AnalysisFailureCode,
        message: str,
        *,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class ProviderFailureCode(StrEnum):
    """Provider-level categories that are safe to map into public failures."""

    AUTHENTICATION = "authentication"
    PAYMENT_REQUIRED = "payment_required"
    RATE_LIMITED = "rate_limited"
    INVALID_REQUEST = "invalid_request"
    TIMEOUT = "timeout"
    NETWORK = "network"
    INVALID_RESPONSE = "invalid_response"
    UNAVAILABLE = "unavailable"


class ProviderError(Exception):
    """A provider failure stripped of response bodies and customer content."""

    def __init__(self, code: ProviderFailureCode, *, retryable: bool) -> None:
        super().__init__(code.value)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class SourceNumber:
    displayed_value: str
    value: float
    unit: str | None
    currency: str | None
    scale_factor: float | None
    period: str | None


@dataclass(frozen=True)
class AnalysisSourceBlock:
    page_number: int
    block_id: str
    block_type: str
    text: str
    numbers: tuple[SourceNumber, ...]


@dataclass(frozen=True)
class AnalysisRequest:
    document_id: str
    blocks: tuple[AnalysisSourceBlock, ...]
    requested_slide_count: int
    density_profile: PresentationDensity = PresentationDensity.BALANCED
    density_constraints: DensityConstraints | None = None


@dataclass(frozen=True)
class ProviderTelemetry:
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    external_cost_usd: float = 0


@dataclass(frozen=True)
class ProviderAnalysis:
    output: dict[str, Any]
    telemetry: ProviderTelemetry


@dataclass(frozen=True)
class AnalysisTelemetry:
    provider: str
    model: str
    duration_ms: float
    provider_calls: int
    repair_attempts: int
    input_tokens: int
    output_tokens: int
    external_cost_usd: float
    fallback_used: bool = False


@dataclass(frozen=True)
class AnalysisResult:
    analysis: dict[str, Any]
    telemetry: AnalysisTelemetry
