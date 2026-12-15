from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import Uuid


class Base(DeclarativeBase):
    pass


class LegalActRow(Base):
    __tablename__ = "legal_acts"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(1000), nullable=False)
    act_type: Mapped[str | None] = mapped_column(String(80))
    number: Mapped[str | None] = mapped_column(String(100))
    adopted_on: Mapped[date | None] = mapped_column(Date)
    issuing_authority: Mapped[str | None] = mapped_column(String(500))
    jurisdiction: Mapped[str] = mapped_column(String(30), nullable=False, default="federal")
    categories: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    article_refs: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    official_source_url: Mapped[str | None] = mapped_column(String(2000))
    legal_status: Mapped[str] = mapped_column(String(40), nullable=False, default="unknown")
    verification_status: Mapped[str] = mapped_column(
        String(50), nullable=False, default="unverified"
    )
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LegalActVersionRow(Base):
    __tablename__ = "legal_act_versions"
    __table_args__ = (
        UniqueConstraint("act_id", "content_sha256", name="uq_legal_act_version_hash"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    act_id: Mapped[UUID] = mapped_column(ForeignKey("legal_acts.id"), nullable=False, index=True)
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_through: Mapped[date | None] = mapped_column(Date)
    text_content: Mapped[str | None] = mapped_column(Text)
    original_path: Mapped[str | None] = mapped_column(String(2000))
    source_url: Mapped[str] = mapped_column(String(2000), nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    verification_status: Mapped[str] = mapped_column(String(40), nullable=False)
    completeness_status: Mapped[str] = mapped_column(String(40), nullable=False)
    version_kind: Mapped[str] = mapped_column(String(40), nullable=False)


class LegalActRelationRow(Base):
    __tablename__ = "legal_act_relations"
    __table_args__ = (
        UniqueConstraint(
            "source_act_id", "target_act_id", "relation_type", name="uq_legal_act_relation"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    source_act_id: Mapped[UUID] = mapped_column(
        ForeignKey("legal_acts.id"), nullable=False, index=True
    )
    target_act_id: Mapped[UUID] = mapped_column(
        ForeignKey("legal_acts.id"), nullable=False, index=True
    )
    relation_type: Mapped[str] = mapped_column(String(40), nullable=False)
    source_url: Mapped[str] = mapped_column(String(2000), nullable=False)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WatchlistRow(Base):
    __tablename__ = "regulation_watchlist"
    __table_args__ = (UniqueConstraint("act_id", name="uq_watchlist_act"),)

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    act_id: Mapped[UUID] = mapped_column(ForeignKey("legal_acts.id"), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class OrganizationRow(Base):
    __tablename__ = "organizations"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(300), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class UserRow(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id"), nullable=False, index=True
    )
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(500), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuthSessionRow(Base):
    __tablename__ = "auth_sessions"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SourceCheckRow(Base):
    __tablename__ = "regulation_source_checks"
    __table_args__ = (
        Index(
            "uq_regulation_source_checks_one_running",
            "source_name",
            unique=True,
            postgresql_where=text("status = 'running'"),
            sqlite_where=text("status = 'running'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    source_name: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publication_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_message: Mapped[str | None] = mapped_column(String(1000))
    coverage_start: Mapped[date | None] = mapped_column(Date)
    coverage_through: Mapped[date | None] = mapped_column(Date)
    coverage_state: Mapped[str] = mapped_column(String(40), nullable=False, default="not_reported")
    coverage_message: Mapped[str | None] = mapped_column(String(1000))
    requested_from: Mapped[date | None] = mapped_column(Date)
    requested_through: Mapped[date | None] = mapped_column(Date)
    processed_through: Mapped[date | None] = mapped_column(Date)


class PublicationRow(Base):
    __tablename__ = "regulation_publications"
    __table_args__ = (
        UniqueConstraint("source_name", "dedup_key", name="uq_publication_source_dedup"),
        UniqueConstraint("source_name", "external_id", name="uq_publication_source_external_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    source_name: Mapped[str] = mapped_column(String(100), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(500))
    dedup_key: Mapped[str] = mapped_column(String(600), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    link_state: Mapped[str] = mapped_column(String(30), nullable=False)
    affected_act_id: Mapped[UUID | None] = mapped_column(ForeignKey("legal_acts.id"))
    source_url: Mapped[str | None] = mapped_column(String(2000))
    published_on: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    effective_on: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    artifact_path: Mapped[str] = mapped_column(String(2000), nullable=False)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    processing_state: Mapped[str] = mapped_column(String(30), nullable=False)
    source_metadata: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class ClinicDocumentRow(Base):
    __tablename__ = "clinic_documents"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id"), nullable=False, index=True
    )
    external_key: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    document_kind: Mapped[str] = mapped_column(String(40), nullable=False, default="internal")
    source_url: Mapped[str | None] = mapped_column(String(2000))
    topic_tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    regulatory_act_external_ids: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ClinicDocumentVersionRow(Base):
    __tablename__ = "clinic_document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "version_number", name="uq_clinic_document_version"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    document_id: Mapped[UUID] = mapped_column(ForeignKey("clinic_documents.id"), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    docx_path: Mapped[str | None] = mapped_column(String(2000))
    docx_sha256: Mapped[str | None] = mapped_column(String(64))
    regulatory_analysis_status: Mapped[str] = mapped_column(
        String(40), nullable=False, default="not_started"
    )
    regulatory_analysis_error: Mapped[dict | None] = mapped_column(JSON)
    regulatory_analysis_result: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    change_reason: Mapped[str | None] = mapped_column(Text)


class ClinicDocumentRegulatoryLinkRow(Base):
    __tablename__ = "clinic_document_regulatory_links"
    __table_args__ = (
        UniqueConstraint(
            "document_version_id", "dedupe_key", name="uq_clinic_doc_reg_link_version_dedupe"
        ),
        Index("ix_clinic_doc_reg_links_org_document", "organization_id", "document_id"),
        Index("ix_clinic_doc_reg_links_version", "document_version_id"),
        Index("ix_clinic_doc_reg_links_act", "act_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id"), nullable=False)
    document_id: Mapped[UUID] = mapped_column(ForeignKey("clinic_documents.id"), nullable=False)
    document_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("clinic_document_versions.id"), nullable=False
    )
    act_id: Mapped[UUID | None] = mapped_column(ForeignKey("legal_acts.id"))
    legal_act_version_id: Mapped[UUID | None] = mapped_column(ForeignKey("legal_act_versions.id"))
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    method: Mapped[str] = mapped_column(String(20), nullable=False)
    reference_text: Mapped[str | None] = mapped_column(Text)
    article_refs: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    document_excerpt: Mapped[str | None] = mapped_column(Text)
    legal_basis: Mapped[str | None] = mapped_column(Text)
    explanation: Mapped[str | None] = mapped_column(Text)
    uncertainty: Mapped[str | None] = mapped_column(Text)
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DocumentChangeProposalRow(Base):
    __tablename__ = "document_change_proposals"
    __table_args__ = (
        UniqueConstraint("publication_id", "document_id", name="uq_proposal_publication_document"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    publication_id: Mapped[UUID] = mapped_column(
        ForeignKey("regulation_publications.id"), nullable=False
    )
    document_id: Mapped[UUID] = mapped_column(ForeignKey("clinic_documents.id"), nullable=False)
    base_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("clinic_document_versions.id"), nullable=False
    )
    before_text: Mapped[str] = mapped_column(Text, nullable=False)
    proposed_text: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    source_excerpt: Mapped[list[dict]] = mapped_column(JSON, nullable=False, default=list)
    prepared_docx_path: Mapped[str | None] = mapped_column(String(2000))
    prepared_docx_sha256: Mapped[str | None] = mapped_column(String(64))
    additional_outputs: Mapped[list[dict] | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    decision_note: Mapped[str | None] = mapped_column(Text)


class DocumentImpactReviewRow(Base):
    """Append-only human decisions about one publication/document/version impact."""

    __tablename__ = "document_impact_reviews"
    __table_args__ = (
        Index(
            "ix_document_impact_reviews_result_created", "analysis_result_id", "created_at"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    analysis_result_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    publication_id: Mapped[UUID] = mapped_column(
        ForeignKey("regulation_publications.id"), nullable=False
    )
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id"), nullable=False)
    document_id: Mapped[UUID] = mapped_column(ForeignKey("clinic_documents.id"), nullable=False)
    document_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("clinic_document_versions.id"), nullable=False
    )
    decision: Mapped[str] = mapped_column(String(40), nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    reviewer_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    evidence_description: Mapped[str | None] = mapped_column(Text)
    evidence_links: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
