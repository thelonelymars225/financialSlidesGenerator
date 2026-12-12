"""Immutable slide-generation job state and safe typed failures."""

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any

from financial_slides_api.domain.analysis import AnalysisTelemetry
from financial_slides_api.domain.presentation import MIN_SLIDE_COUNT, PresentationDensity


class GenerationStatus(StrEnum):
    QUEUED = "queued"
    ANALYZING = "analyzing"
    RENDERING = "rendering"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True)
class GenerationFailure:
    code: str
    message: str
    retryable: bool


@dataclass(frozen=True)
class GenerationJob:
    id: str
    extraction_job_id: str
    owner_id: str
    deck_type: str
    slide_count: int
    density_profile: PresentationDensity
    request_key: str
    status: GenerationStatus
    progress: int
    attempt_count: int
    max_attempts: int
    created_at: datetime
    updated_at: datetime
    failure: GenerationFailure | None = None
    analysis_telemetry: AnalysisTelemetry | None = None
    slide_spec: dict[str, Any] | None = None
    artifact: bytes | None = None


class GenerationError(Exception):
    """Base generation-domain error."""


class GenerationNotFoundError(GenerationError):
    """The job is missing or belongs to another owner."""


class GenerationNotReadyError(GenerationError):
    """The requested result is not available."""


class GenerationConflictError(GenerationError):
    """The requested transition is not allowed."""


class InsufficientEvidenceError(GenerationError):
    """The analysis supports fewer distinct slides than were requested.

    The compiler raises this instead of padding the deck with copied slides, so the
    user gets an explicit reason and can add source material or ask for fewer slides.
    """

    code = "insufficient_evidence"

    def __init__(self, supported_slide_count: int, requested_slide_count: int) -> None:
        self.supported_slide_count = supported_slide_count
        self.requested_slide_count = requested_slide_count
        if supported_slide_count >= MIN_SLIDE_COUNT:
            message = (
                f"The source supports {supported_slide_count} distinct slides, but "
                f"{requested_slide_count} were requested. Request {supported_slide_count} "
                "slides or add more source material."
            )
        else:
            message = (
                f"The source supports only {supported_slide_count} distinct slides, but "
                f"{requested_slide_count} were requested and decks need at least "
                f"{MIN_SLIDE_COUNT}. Add more source material."
            )
        super().__init__(message)
        self.message = message


def transition(
    job: GenerationJob,
    status: GenerationStatus,
    progress: int,
    now: datetime,
) -> GenerationJob:
    return replace(job, status=status, progress=progress, updated_at=now)
