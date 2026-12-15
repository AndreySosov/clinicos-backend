from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class SourceCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_date: date | None = None
    through_date: date | None = None


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str
    password: str


class ProposalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_note: str | None = None


class DocumentImpactReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal[
        "no_issue_found",
        "document_change_required",
        "process_change_required",
        "more_information_required",
    ]
    rationale: str = Field(min_length=1, max_length=10000)
    evidence_description: str | None = Field(default=None, max_length=5000)
    evidence_links: list[str] = Field(default_factory=list, max_length=20)


class DocumentRegulatoryActsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    regulatory_act_external_ids: list[str]


class DocumentRegulatoryAnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm_no_patient_data_or_personal_data: bool


class DashboardRelatedLink(BaseModel):
    id: UUID
    title: str
    href: str
    status: str | None = None
    description: str | None = None


class DashboardLinks(BaseModel):
    publication: DashboardRelatedLink
    documents: list[DashboardRelatedLink]
    proposals: list[DashboardRelatedLink]


class DashboardAttentionItem(BaseModel):
    id: str
    type: Literal["regulatory_event"]
    title: str
    action: str
    status: Literal["pending_review", "needs_review"]
    detected_at: datetime
    priority: Literal["low", "normal", "high"] | None = None
    publication_id: UUID
    document_ids: list[UUID] = Field(default_factory=list)
    proposal_ids: list[UUID] = Field(default_factory=list)
    links: DashboardLinks


class DashboardAttention(BaseModel):
    items: list[DashboardAttentionItem]
    total: int
    limit: int
    offset: int


class DashboardCoverageArea(BaseModel):
    id: str
    label: str
    act_count: int


class DashboardCompliance(BaseModel):
    status: Literal["not_assessed"]
    message: str
    available_areas: list[DashboardCoverageArea]


class DashboardPeriod(BaseModel):
    start: datetime
    end: datetime
    timezone: Literal["UTC"] = "UTC"
    rule: Literal["rolling_30_days_start_inclusive_end_exclusive"] = (
        "rolling_30_days_start_inclusive_end_exclusive"
    )


class DashboardActivity30d(BaseModel):
    period: DashboardPeriod
    source_checks_completed: int = Field(
        description=(
            "Finished source-check attempts, including failed attempts, counted by finished_at."
        )
    )
    publications_processed: int = Field(
        description="Unique persisted publication records, counted by detected_at."
    )
    potentially_applicable_changes: int = Field(
        description=(
            "Unique publications classified as change_detected with an affected act; "
            "this does not confirm legal applicability."
        )
    )
    proposals_prepared: int = Field(description="Organization proposals counted by created_at.")
    proposals_approved: int = Field(
        description="Organization proposals accepted in the period, counted by decided_at."
    )
    document_versions_created: int = Field(
        description="Versions belonging to the organization, counted by created_at."
    )


class DashboardOverview(BaseModel):
    generated_at: datetime
    attention: DashboardAttention
    compliance: DashboardCompliance
    activity_30d: DashboardActivity30d
