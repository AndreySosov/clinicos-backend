from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PublicationKind(StrEnum):
    AMENDMENT = "amendment"
    CONSOLIDATED_EDITION = "consolidated_edition"
    OTHER = "other"


class LinkState(StrEnum):
    LINKED = "linked"
    NEEDS_REVIEW = "needs_review"
    UNLINKED = "unlinked"


class CheckStatus(StrEnum):
    RUNNING = "running"
    CHECKED_NO_CHANGES = "checked_no_changes"
    PUBLICATIONS_FOUND = "publications_found"
    INCOMPLETE_COVERAGE = "incomplete_coverage"
    FAILED = "failed"


class LegalAct(StrictModel):
    id: UUID = Field(default_factory=uuid4)
    external_id: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=1000)
    number: str | None = Field(default=None, max_length=100)
    act_type: str | None = Field(default=None, max_length=80)
    adopted_on: date | None = None
    issuing_authority: str | None = Field(default=None, max_length=500)
    categories: tuple[str, ...] = ()
    legal_status: str = "unknown"


class WatchEntry(StrictModel):
    id: UUID = Field(default_factory=uuid4)
    act_id: UUID
    enabled: bool = True


class SourcePublication(StrictModel):
    """Normalized source record; dates are nullable when the source does not establish them."""

    source_name: str = Field(min_length=1, max_length=100)
    external_id: str | None = Field(default=None, max_length=500)
    kind: PublicationKind
    source_url: str | None = Field(default=None, max_length=2000)
    published_on: datetime | None = None
    effective_on: datetime | None = None
    related_act_external_ids: tuple[str, ...] = ()
    source_metadata: dict[str, Any] = Field(default_factory=dict)
    payload: bytes


class SourceBatch(StrictModel):
    """One retrieval result and the source-reported extent of its coverage."""

    publications: tuple[SourcePublication, ...] = ()
    coverage_start: date | None = None
    coverage_through: date | None = None
    coverage_state: str = "not_reported"
    coverage_message: str | None = None


class SourceCheck(StrictModel):
    id: UUID
    source_name: str
    status: CheckStatus
    started_at: datetime
    finished_at: datetime | None = None
    publication_count: int = 0
    error_code: str | None = None
    error_message: str | None = None
    coverage_start: date | None = None
    coverage_through: date | None = None
    coverage_state: str = "not_reported"
    coverage_message: str | None = None
    requested_from: date | None = None
    requested_through: date | None = None
    processed_through: date | None = None


class Publication(StrictModel):
    id: UUID
    source_name: str
    external_id: str | None
    dedup_key: str
    kind: PublicationKind
    link_state: LinkState
    affected_act_id: UUID | None = None
    source_url: str | None = None
    published_on: datetime | None = None
    effective_on: datetime | None = None
    artifact_sha256: str
    artifact_path: str
    detected_at: datetime
    processing_state: str


class CheckResult(StrictModel):
    id: UUID
    status: CheckStatus
    publication_count: int
    error_message: str | None = None
    coverage_start: date | None = None
    coverage_through: date | None = None
    coverage_state: str = "not_reported"
    coverage_message: str | None = None
    requested_from: date | None = None
    requested_through: date | None = None
    processed_through: date | None = None
