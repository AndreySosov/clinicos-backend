from __future__ import annotations

from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from sqlalchemy import String, cast, exists, func, literal, or_, select
from sqlalchemy.orm import Session

from api.authentication import CurrentPrincipalDep, get_current_principal
from api.dependencies import SessionDep
from api.presenters import publication_json
from config import get_settings
from regulations.infrastructure.models import (
    ClinicDocumentRegulatoryLinkRow,
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    LegalActRelationRow,
    LegalActRow,
    LegalActVersionRow,
    PublicationRow,
    SourceCheckRow,
)

router = APIRouter(
    prefix="/api/legal-acts",
    tags=["Нормативная база"],
    dependencies=[Depends(get_current_principal)],
)

_CURRENTNESS_CONFIRMED = {"verified_current", "currentness_confirmed"}
_HISTORICAL_STATUSES = {"repealed", "expired", "not_in_force", "historical"}
_SUCCESSFUL_CHECKS = {"checked_no_changes", "publications_found"}


def _full_text_exists():
    return exists(
        select(LegalActVersionRow.id).where(
            LegalActVersionRow.act_id == LegalActRow.id,
            LegalActVersionRow.completeness_status == "full",
            LegalActVersionRow.text_content.is_not(None),
            LegalActVersionRow.text_content != "",
        )
    )


def _clinic_link_exists(organization_id: UUID):
    return exists(
        select(ClinicDocumentRegulatoryLinkRow.id)
        .join(
            ClinicDocumentRow,
            ClinicDocumentRow.id == ClinicDocumentRegulatoryLinkRow.document_id,
        )
        .where(
            ClinicDocumentRegulatoryLinkRow.act_id == LegalActRow.id,
            ClinicDocumentRegulatoryLinkRow.organization_id == organization_id,
            ClinicDocumentRow.organization_id == organization_id,
            ClinicDocumentRow.archived_at.is_(None),
        )
    ) | exists(
        select(ClinicDocumentRow.id).where(
            ClinicDocumentRow.organization_id == organization_id,
            ClinicDocumentRow.archived_at.is_(None),
            cast(ClinicDocumentRow.regulatory_act_external_ids, String).ilike(
                literal('%"') + LegalActRow.external_id + literal('"%')
            ),
        )
    )


def _currentness_status(act: LegalActRow) -> str:
    if act.legal_status in _HISTORICAL_STATUSES:
        return "historical"
    if act.legal_status in {"not_yet_in_force", "future"}:
        return "future"
    if act.verification_status in _CURRENTNESS_CONFIRMED:
        return "confirmed"
    if act.verification_status in {"unverified", "unknown", ""}:
        return "unknown"
    return "needs_review"


def _text_state(versions: list[LegalActVersionRow]) -> str:
    if any(
        version.completeness_status == "full"
        and version.text_content
        and version.text_content.strip()
        for version in versions
    ):
        return "full"
    if any(version.text_content and version.text_content.strip() for version in versions):
        return "partial"
    if any(
        version.completeness_status not in {"extraction_failed", "unavailable"}
        for version in versions
    ):
        return "partial"
    return "missing" if not versions else "error"


def _act_summary(
    act: LegalActRow,
    versions: list[LegalActVersionRow],
    related_documents_count: int,
) -> dict:
    latest = max(versions, key=lambda version: version.retrieved_at, default=None)
    return {
        "id": str(act.id),
        "external_id": act.external_id,
        "title": act.title,
        "act_type": act.act_type,
        "number": act.number,
        "adopted_on": act.adopted_on.isoformat() if act.adopted_on else None,
        "issuing_authority": act.issuing_authority,
        "jurisdiction": act.jurisdiction,
        "categories": act.categories or [],
        "article_refs": act.article_refs or [],
        "legal_status": act.legal_status,
        "verification_status": act.verification_status,
        "currentness_status": _currentness_status(act),
        "text_state": _text_state(versions),
        "has_full_text": _text_state(versions) == "full",
        "latest_available_revision_date": (
            latest.valid_from.isoformat() if latest and latest.valid_from else None
        ),
        "latest_version_retrieved_at": latest.retrieved_at.isoformat() if latest else None,
        "last_checked_at": act.last_checked_at.isoformat() if act.last_checked_at else None,
        "official_source_url": act.official_source_url,
        "related_documents_count": related_documents_count,
        "available_versions_count": len(versions),
    }


def _versions_for_acts(
    session: Session, act_ids: list[UUID]
) -> dict[UUID, list[LegalActVersionRow]]:
    if not act_ids:
        return {}
    versions = session.scalars(
        select(LegalActVersionRow)
        .where(LegalActVersionRow.act_id.in_(act_ids))
        .order_by(LegalActVersionRow.retrieved_at.desc())
    )
    result: dict[UUID, list[LegalActVersionRow]] = {act_id: [] for act_id in act_ids}
    for version in versions:
        result[version.act_id].append(version)
    return result


def _related_document_counts(
    session: Session, act_ids: list[UUID], organization_id: UUID
) -> dict[UUID, int]:
    if not act_ids:
        return {}
    act_external_ids = {
        act.id: act.external_id
        for act in session.scalars(select(LegalActRow).where(LegalActRow.id.in_(act_ids)))
    }
    document_ids_by_act: dict[UUID, set[UUID]] = {act_id: set() for act_id in act_ids}
    rows = session.execute(
        select(
            ClinicDocumentRegulatoryLinkRow.act_id,
            ClinicDocumentRow.id,
        )
        .join(
            ClinicDocumentRow,
            ClinicDocumentRow.id == ClinicDocumentRegulatoryLinkRow.document_id,
        )
        .where(
            ClinicDocumentRegulatoryLinkRow.act_id.in_(act_ids),
            ClinicDocumentRegulatoryLinkRow.organization_id == organization_id,
            ClinicDocumentRow.organization_id == organization_id,
            ClinicDocumentRow.archived_at.is_(None),
        )
    )
    for act_id, document_id in rows:
        if act_id is not None:
            document_ids_by_act[act_id].add(document_id)
    docs = session.scalars(
        select(ClinicDocumentRow).where(
            ClinicDocumentRow.organization_id == organization_id,
            ClinicDocumentRow.archived_at.is_(None),
        )
    )
    for document in docs:
        selected_external_ids = set(document.regulatory_act_external_ids or [])
        for act_id, external_id in act_external_ids.items():
            if external_id in selected_external_ids:
                document_ids_by_act[act_id].add(document.id)
    return {act_id: len(document_ids) for act_id, document_ids in document_ids_by_act.items()}


@router.get("/summary", summary="Сводка нормативной базы")
def get_legal_catalog_summary(session: SessionDep) -> dict:
    full_text = _full_text_exists()
    total = session.scalar(select(func.count()).select_from(LegalActRow)) or 0
    full_text_count = (
        session.scalar(select(func.count()).select_from(LegalActRow).where(full_text)) or 0
    )
    confirmed_count = (
        session.scalar(
            select(func.count())
            .select_from(LegalActRow)
            .where(LegalActRow.verification_status.in_(_CURRENTNESS_CONFIRMED))
        )
        or 0
    )
    needs_review_count = (
        session.scalar(
            select(func.count())
            .select_from(LegalActRow)
            .where(or_(~full_text, ~LegalActRow.verification_status.in_(_CURRENTNESS_CONFIRMED)))
        )
        or 0
    )
    latest_check = session.scalar(
        select(SourceCheckRow)
        .where(
            SourceCheckRow.status.in_(_SUCCESSFUL_CHECKS),
            SourceCheckRow.coverage_state == "source_reported_complete",
            SourceCheckRow.finished_at.is_not(None),
            SourceCheckRow.error_code.is_(None),
        )
        .order_by(SourceCheckRow.finished_at.desc())
        .limit(1)
    )
    catalog_rows = list(
        session.execute(
            select(
                LegalActRow.categories,
                LegalActRow.act_type,
                LegalActRow.legal_status,
            )
        )
    )
    return {
        "total_acts": total,
        "acts_with_full_text": full_text_count,
        "acts_with_confirmed_currentness": confirmed_count,
        "acts_missing_text_or_needing_review": needs_review_count,
        "last_successful_source_check_at": (
            latest_check.finished_at.isoformat()
            if latest_check and latest_check.finished_at
            else None
        ),
        "categories": sorted(
            {category for categories, _, _ in catalog_rows for category in (categories or [])}
        ),
        "act_types": sorted({act_type for _, act_type, _ in catalog_rows if act_type}),
        "legal_statuses": sorted({status for _, _, status in catalog_rows if status}),
    }


@router.get("", summary="Каталог нормативных актов")
def list_legal_acts(
    session: SessionDep,
    principal: CurrentPrincipalDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[str | None, Query(max_length=200)] = None,
    category: Annotated[str | None, Query(max_length=80)] = None,
    act_type: Annotated[str | None, Query(max_length=80)] = None,
    legal_status: Annotated[str | None, Query(max_length=40)] = None,
    has_full_text: bool | None = None,
    currentness: Annotated[
        str | None,
        Query(pattern="^(confirmed|needs_review|historical|future|unknown)$"),
    ] = None,
    linked_to_clinic: bool | None = None,
) -> dict:
    conditions = []
    if category:
        conditions.append(cast(LegalActRow.categories, String).ilike(f"%{category}%"))
    if act_type:
        conditions.append(LegalActRow.act_type == act_type)
    if legal_status:
        conditions.append(LegalActRow.legal_status == legal_status)
    if has_full_text is not None:
        conditions.append(_full_text_exists() if has_full_text else ~_full_text_exists())
    if currentness == "confirmed":
        conditions.append(LegalActRow.verification_status.in_(_CURRENTNESS_CONFIRMED))
    elif currentness == "needs_review":
        conditions.append(
            ~LegalActRow.verification_status.in_(_CURRENTNESS_CONFIRMED)
            & ~LegalActRow.legal_status.in_(_HISTORICAL_STATUSES)
        )
    elif currentness == "historical":
        conditions.append(LegalActRow.legal_status.in_(_HISTORICAL_STATUSES))
    elif currentness == "future":
        conditions.append(LegalActRow.legal_status.in_({"not_yet_in_force", "future"}))
    elif currentness == "unknown":
        conditions.append(LegalActRow.verification_status.in_({"unverified", "unknown", ""}))
    if linked_to_clinic is not None:
        link_exists = _clinic_link_exists(principal.organization_id)
        conditions.append(link_exists if linked_to_clinic else ~link_exists)
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        term = f"%{escaped}%"
        text_match = exists(
            select(LegalActVersionRow.id).where(
                LegalActVersionRow.act_id == LegalActRow.id,
                LegalActVersionRow.text_content.ilike(term, escape="\\"),
            )
        )
        conditions.append(
            or_(
                LegalActRow.external_id.ilike(term, escape="\\"),
                LegalActRow.number.ilike(term, escape="\\"),
                LegalActRow.title.ilike(term, escape="\\"),
                LegalActRow.issuing_authority.ilike(term, escape="\\"),
                text_match,
            )
        )

    query = select(LegalActRow)
    if conditions:
        query = query.where(*conditions)
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    acts = list(
        session.scalars(
            query.order_by(LegalActRow.title, LegalActRow.external_id).offset(offset).limit(limit)
        )
    )
    act_ids = [act.id for act in acts]
    versions = _versions_for_acts(session, act_ids)
    related_counts = _related_document_counts(session, act_ids, principal.organization_id)
    return {
        "items": [
            _act_summary(act, versions.get(act.id, []), related_counts.get(act.id, 0))
            for act in acts
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _get_act(session: Session, act_id: UUID) -> LegalActRow:
    act = session.get(LegalActRow, act_id)
    if act is None:
        raise LookupError("Нормативный акт не найден")
    return act


@router.get("/{act_id}", summary="Карточка нормативного акта")
def get_legal_act(
    act_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    act = _get_act(session, act_id)
    versions = list(
        session.scalars(
            select(LegalActVersionRow)
            .where(LegalActVersionRow.act_id == act.id)
            .order_by(LegalActVersionRow.retrieved_at.desc())
        )
    )
    related_count = _related_document_counts(session, [act.id], principal.organization_id).get(
        act.id, 0
    )
    changing_publications = _matching_publications(session, act)
    return {
        **_act_summary(act, versions, related_count),
        "monitoring": {
            "in_catalog": True,
            "linked_to_clinic": related_count > 0,
            "related_publications_count": len(changing_publications),
            "currentness_status": _currentness_status(act),
            "explanation": (
                "ClinicOS автоматически анализирует новые нормативные публикации и выявляет "
                "изменения законодательства, потенциально применимые к деятельности клиники. "
                "Ручная настройка списка наблюдения не требуется."
            ),
        },
    }


def _version_json(version: LegalActVersionRow) -> dict:
    return {
        "id": str(version.id),
        "valid_from": version.valid_from.isoformat() if version.valid_from else None,
        "valid_through": version.valid_through.isoformat() if version.valid_through else None,
        "source_url": version.source_url,
        "verification_status": version.verification_status,
        "completeness_status": version.completeness_status,
        "version_kind": version.version_kind,
        "retrieved_at": version.retrieved_at.isoformat(),
        "has_text": bool(version.text_content and version.text_content.strip()),
        "has_original": bool(version.original_path),
        "is_currentness_confirmed": version.verification_status in _CURRENTNESS_CONFIRMED,
    }


def _get_version(session: Session, act_id: UUID, version_id: UUID) -> LegalActVersionRow:
    version = session.scalar(
        select(LegalActVersionRow).where(
            LegalActVersionRow.id == version_id,
            LegalActVersionRow.act_id == act_id,
        )
    )
    if version is None:
        raise LookupError("Редакция нормативного акта не найдена")
    return version


@router.get("/{act_id}/versions", summary="Редакции нормативного акта")
def list_legal_act_versions(act_id: UUID, session: SessionDep) -> list[dict]:
    _get_act(session, act_id)
    versions = session.scalars(
        select(LegalActVersionRow)
        .where(LegalActVersionRow.act_id == act_id)
        .order_by(LegalActVersionRow.retrieved_at.desc())
    )
    return [_version_json(version) for version in versions]


@router.get("/{act_id}/versions/{version_id}", summary="Текст редакции нормативного акта")
def get_legal_act_version_text(act_id: UUID, version_id: UUID, session: SessionDep) -> dict:
    _get_act(session, act_id)
    version = _get_version(session, act_id, version_id)
    return {**_version_json(version), "text": version.text_content}


@router.get("/{act_id}/versions/{version_id}/original", summary="Скачать оригинал редакции")
def download_legal_act_original(act_id: UUID, version_id: UUID, session: SessionDep):
    act = _get_act(session, act_id)
    version = _get_version(session, act_id, version_id)
    if not version.original_path:
        raise LookupError("Оригинал для этой редакции отсутствует")
    artifact_root = (get_settings().data_dir / "artifacts").resolve()
    path = Path(version.original_path).resolve()
    if not path.is_relative_to(artifact_root) or not path.is_file():
        raise LookupError("Сохранённый оригинал недоступен")
    suffix = Path(urlsplit(version.source_url).path).suffix.lower()
    if suffix not in {".pdf", ".docx", ".doc", ".rtf", ".txt", ".html"}:
        suffix = ".bin"
    base = "-".join(part for part in (act.act_type, act.number, act.external_id) if part)
    safe_base = "".join(char if char.isalnum() or char in "-_." else "-" for char in base)
    return FileResponse(path, filename=f"{safe_base or 'legal-act'}{suffix}")


@router.get("/{act_id}/relations", summary="Связанные нормативные акты")
def list_legal_act_relations(act_id: UUID, session: SessionDep) -> list[dict]:
    act = _get_act(session, act_id)
    outgoing = session.execute(
        select(LegalActRelationRow, LegalActRow)
        .join(LegalActRow, LegalActRow.id == LegalActRelationRow.target_act_id)
        .where(LegalActRelationRow.source_act_id == act.id)
    )
    incoming = session.execute(
        select(LegalActRelationRow, LegalActRow)
        .join(LegalActRow, LegalActRow.id == LegalActRelationRow.source_act_id)
        .where(LegalActRelationRow.target_act_id == act.id)
    )
    relations = []
    for relation, related in outgoing:
        relations.append(_relation_json(relation, related, "outgoing"))
    for relation, related in incoming:
        relations.append(_relation_json(relation, related, "incoming"))
    return relations


def _relation_json(relation: LegalActRelationRow, related: LegalActRow, direction: str) -> dict:
    return {
        "id": str(relation.id),
        "relation_type": relation.relation_type,
        "direction": direction,
        "verified_at": relation.verified_at.isoformat(),
        "source_url": relation.source_url,
        "related_act": {
            "id": str(related.id),
            "external_id": related.external_id,
            "title": related.title,
            "number": related.number,
            "act_type": related.act_type,
            "legal_status": related.legal_status,
        },
    }


def _publication_mentions_act(publication: PublicationRow, act: LegalActRow) -> bool:
    if publication.affected_act_id == act.id:
        return True
    metadata = publication.source_metadata or {}
    analysis = metadata.get("change_analysis") or {}
    if analysis.get("affected_act_external_id") == act.external_id:
        return True
    for key in ("candidate_act_external_ids", "prefilter_candidate_act_external_ids"):
        if act.external_id in (metadata.get(key) or []):
            return True
    return any(
        isinstance(mention, dict) and mention.get("act_external_id") == act.external_id
        for mention in metadata.get("detected_act_mentions", [])
    )


def _matching_publications(session: Session, act: LegalActRow) -> list[PublicationRow]:
    candidates = session.scalars(
        select(PublicationRow)
        .where(
            or_(
                PublicationRow.affected_act_id == act.id,
                cast(PublicationRow.source_metadata, String).ilike(f"%{act.external_id}%"),
            )
        )
        .order_by(PublicationRow.published_on.desc(), PublicationRow.detected_at.desc())
    )
    return [
        publication for publication in candidates if _publication_mentions_act(publication, act)
    ]


@router.get("/{act_id}/publications", summary="Публикации, связанные с нормативным актом")
def list_legal_act_publications(
    act_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> list[dict]:
    act = _get_act(session, act_id)
    return [
        publication_json(session, publication, principal.organization_id)
        for publication in _matching_publications(session, act)
    ]


@router.get("/{act_id}/documents", summary="Документы клиники, связанные с нормативным актом")
def list_legal_act_documents(
    act_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> list[dict]:
    act = _get_act(session, act_id)
    rows = list(
        session.execute(
            select(ClinicDocumentRegulatoryLinkRow, ClinicDocumentRow, ClinicDocumentVersionRow)
            .join(
                ClinicDocumentRow,
                ClinicDocumentRow.id == ClinicDocumentRegulatoryLinkRow.document_id,
            )
            .join(
                ClinicDocumentVersionRow,
                ClinicDocumentVersionRow.id == ClinicDocumentRegulatoryLinkRow.document_version_id,
            )
            .where(
                ClinicDocumentRegulatoryLinkRow.act_id == act_id,
                ClinicDocumentRegulatoryLinkRow.organization_id == principal.organization_id,
                ClinicDocumentRow.organization_id == principal.organization_id,
                ClinicDocumentRow.archived_at.is_(None),
            )
            .order_by(ClinicDocumentRow.title, ClinicDocumentVersionRow.version_number.desc())
        )
    )
    result = [
        {
            "document": {
                "id": str(document.id),
                "title": document.title,
                "document_kind": document.document_kind,
            },
            "version": {
                "id": str(version.id),
                "number": version.version_number,
                "created_at": version.created_at.isoformat(),
            },
            "link": {
                "id": str(link.id),
                "status": link.status,
                "method": link.method,
                "reference_text": link.reference_text,
                "article_refs": link.article_refs or [],
                "document_excerpt": link.document_excerpt,
                "legal_basis": link.legal_basis,
                "explanation": link.explanation,
                "uncertainty": link.uncertainty,
                "created_at": link.created_at.isoformat(),
            },
            "last_impact": _latest_document_impact(
                session, act, document.id
            ),
        }
        for link, document, version in rows
    ]
    documents_with_links = {item[1].id for item in rows}
    direct_documents = session.scalars(
        select(ClinicDocumentRow).where(
            ClinicDocumentRow.organization_id == principal.organization_id,
            ClinicDocumentRow.archived_at.is_(None),
        )
    )
    for document in direct_documents:
        if document.id in documents_with_links or act.external_id not in (
            document.regulatory_act_external_ids or []
        ):
            continue
        version = session.scalar(
            select(ClinicDocumentVersionRow)
            .where(ClinicDocumentVersionRow.document_id == document.id)
            .order_by(ClinicDocumentVersionRow.version_number.desc())
            .limit(1)
        )
        result.append(
            {
                "document": {
                    "id": str(document.id),
                    "title": document.title,
                    "document_kind": document.document_kind,
                },
                "version": (
                    {
                        "id": str(version.id),
                        "number": version.version_number,
                        "created_at": version.created_at.isoformat(),
                    }
                    if version
                    else None
                ),
                "link": {
                    "id": None,
                    "status": "needs_review",
                    "method": "catalog_selection",
                    "reference_text": None,
                    "article_refs": [],
                    "document_excerpt": None,
                    "legal_basis": (
                        "Акт указан в привязках документа; "
                        "автоматическое подтверждение связи отсутствует."
                    ),
                    "explanation": None,
                    "uncertainty": "Требуется проверка основания связи.",
                    "created_at": None,
                },
                "last_impact": _latest_document_impact(
                    session, act, document.id
                ),
            }
        )
    result.sort(
        key=lambda item: (
            item["document"]["title"].casefold(),
            -(item["version"]["number"] if item["version"] else 0),
        )
    )
    return result


def _latest_document_impact(
    session: Session, act: LegalActRow, document_id: UUID
) -> dict | None:
    for publication in _matching_publications(session, act):
        for impact in (publication.source_metadata or {}).get("document_impacts", []):
            if not isinstance(impact, dict) or str(impact.get("document_id", "")) != str(
                document_id
            ):
                continue
            # The document id is already restricted to the current principal's organization.
            return {
                "publication_id": str(publication.id),
                "change_status": impact.get("change_status"),
                "impact_status": impact.get("impact_status"),
                "impact_summary": impact.get("impact_summary"),
                "needs_review": impact.get("needs_review"),
            }
    return None
