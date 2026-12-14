from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from sqlalchemy import select

from api.authentication import CurrentPrincipalDep, get_current_principal
from api.dependencies import ArtifactStoreDep, SessionDep
from api.presenters import document_json, docx_response
from api.schemas import DocumentRegulatoryActsRequest, DocumentRegulatoryAnalysisRequest
from regulations.clinic_workflow import (
    analyze_document_regulatory_links,
    import_clinic_document,
    import_clinic_document_version,
)
from regulations.infrastructure.document_processing import openai_compatible_json
from regulations.infrastructure.models import (
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    DocumentChangeProposalRow,
    LegalActRow,
)

router = APIRouter(
    prefix="/api/documents",
    tags=["Документы клиники"],
    dependencies=[Depends(get_current_principal)],
)
_MAX_UPLOAD_BYTES = 20_000_000


@router.post("", status_code=201, summary="Загрузить исходный DOCX")
def create_document(
    title: Annotated[str, Form()],
    document: Annotated[UploadFile, File()],
    session: SessionDep,
    artifact_store: ArtifactStoreDep,
    principal: CurrentPrincipalDep,
    regulatory_act_external_ids: Annotated[str, Form()] = "",
    document_kind: Annotated[str, Form()] = "internal",
    source_url: Annotated[str | None, Form()] = None,
) -> dict:
    if not document.filename or not document.filename.lower().endswith(".docx"):
        raise ValueError("Для PoC поддерживается только DOCX")
    docx_bytes = document.file.read(_MAX_UPLOAD_BYTES + 1)
    if len(docx_bytes) > _MAX_UPLOAD_BYTES or document.file.read(1):
        raise ValueError("Размер DOCX превышает 20 МБ")
    act_ids = [value.strip() for value in regulatory_act_external_ids.split(",") if value.strip()]
    for act_id in act_ids:
        if session.scalar(select(LegalActRow.id).where(LegalActRow.external_id == act_id)) is None:
            raise ValueError(f"Нормативный акт {act_id} отсутствует в реестре")
    clinic_document = import_clinic_document(
        session,
        title=title,
        organization_id=principal.organization_id,
        regulatory_act_external_ids=act_ids,
        docx_bytes=docx_bytes,
        artifact_store=artifact_store,
        document_kind=document_kind,
        source_url=source_url,
    )
    session.commit()
    return document_json(session, clinic_document)


@router.get("/regulatory-acts", summary="Список нормативных актов для привязки документа")
def list_regulatory_acts(session: SessionDep) -> list[dict[str, str]]:
    rows = session.execute(
        select(LegalActRow.external_id, LegalActRow.title)
        .order_by(LegalActRow.title, LegalActRow.external_id)
    )
    return [{"external_id": external_id, "title": title} for external_id, title in rows]


@router.put("/{document_id}/regulatory-acts", summary="Связать документ с нормативными актами")
def update_document_regulatory_acts(
    document_id: UUID,
    request: DocumentRegulatoryActsRequest,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    document = _organization_document(session, document_id, principal.organization_id)
    if document is None:
        raise LookupError("Документ клиники не найден")
    if document.archived_at is not None:
        raise ValueError("Архивный документ нельзя перепривязать")

    selected_ids = list(
        dict.fromkeys(value.strip() for value in request.regulatory_act_external_ids)
    )
    if any(not value for value in selected_ids):
        raise ValueError("ID нормативного акта не может быть пустым")
    if selected_ids:
        catalog_ids = set(
            session.scalars(
                select(LegalActRow.external_id)
                .where(LegalActRow.external_id.in_(selected_ids))
            )
        )
        if catalog_ids != set(selected_ids):
            raise ValueError("Выбранный акт отсутствует в нормативном каталоге")

    document.regulatory_act_external_ids = selected_ids
    session.commit()
    return document_json(session, document)


@router.post("/{document_id}/versions", status_code=201, summary="Загрузить новую версию DOCX")
def create_document_version(
    document_id: UUID,
    document: Annotated[UploadFile, File()],
    session: SessionDep,
    artifact_store: ArtifactStoreDep,
    principal: CurrentPrincipalDep,
) -> dict:
    if not document.filename or not document.filename.lower().endswith(".docx"):
        raise ValueError("Для PoC поддерживается только DOCX")
    docx_bytes = document.file.read(_MAX_UPLOAD_BYTES + 1)
    if len(docx_bytes) > _MAX_UPLOAD_BYTES or document.file.read(1):
        raise ValueError("Размер DOCX превышает 20 МБ")
    clinic_document = _organization_document(session, document_id, principal.organization_id)
    import_clinic_document_version(
        session,
        clinic_document,
        docx_bytes=docx_bytes,
        artifact_store=artifact_store,
    )
    session.commit()
    return document_json(session, clinic_document)


@router.post(
    "/{document_id}/versions/{version_number}/regulatory-analysis",
    summary="Явно запустить анализ нормативных связей версии документа",
)
def analyze_document_version_regulatory_links(
    document_id: UUID,
    version_number: int,
    request: DocumentRegulatoryAnalysisRequest,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    if not request.confirm_no_patient_data_or_personal_data:
        raise ValueError(
            "Перед внешним анализом подтвердите отсутствие данных пациентов и персональных данных"
        )
    clinic_document = _organization_document(session, document_id, principal.organization_id)
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(
            ClinicDocumentVersionRow.document_id == clinic_document.id,
            ClinicDocumentVersionRow.version_number == version_number,
        )
    )
    if version is None:
        raise LookupError("Версия документа не найдена")
    analyze_document_regulatory_links(
        session,
        clinic_document,
        version,
        analyzer=openai_compatible_json,
    )
    session.commit()
    return document_json(session, clinic_document)


@router.get("", summary="Список документов клиники")
def list_documents(
    session: SessionDep,
    principal: CurrentPrincipalDep,
    include_archived: Annotated[bool, Query()] = False,
) -> list[dict]:
    query = select(ClinicDocumentRow).where(
        ClinicDocumentRow.organization_id == principal.organization_id
    )
    if not include_archived:
        query = query.where(ClinicDocumentRow.archived_at.is_(None))
    documents = session.scalars(query.order_by(ClinicDocumentRow.title))
    return [document_json(session, document, include_versions=False) for document in documents]


@router.delete("/{document_id}", summary="Убрать документ из активного списка")
def archive_document(
    document_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    document = _organization_document(session, document_id, principal.organization_id)
    archived_at = document.archived_at or datetime.now(UTC)
    if document.archived_at is None:
        document.archived_at = archived_at
    pending_proposals = session.scalars(
        select(DocumentChangeProposalRow).where(
            DocumentChangeProposalRow.document_id == document.id,
            DocumentChangeProposalRow.status == "pending",
        )
    )
    for proposal in pending_proposals:
        proposal.status = "withdrawn"
        proposal.decided_at = archived_at
        proposal.decision_note = "Снято с рассмотрения: документ перемещён в архив."
    session.commit()
    return document_json(session, document, include_versions=False)


@router.post("/{document_id}/restore", summary="Восстановить документ из архива")
def restore_document(
    document_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    document = _organization_document(session, document_id, principal.organization_id)
    if document.archived_at is not None:
        document.archived_at = None
        session.commit()
    return document_json(session, document, include_versions=False)


@router.get("/{document_id}/versions/{version_number}/docx", summary="Скачать версию DOCX")
def get_document_docx(
    document_id: UUID,
    version_number: int,
    session: SessionDep,
    principal: CurrentPrincipalDep,
):
    version = session.scalar(
        select(ClinicDocumentVersionRow)
        .join(ClinicDocumentRow, ClinicDocumentRow.id == ClinicDocumentVersionRow.document_id)
        .where(
            ClinicDocumentRow.organization_id == principal.organization_id,
            ClinicDocumentVersionRow.document_id == document_id,
            ClinicDocumentVersionRow.version_number == version_number,
        )
    )
    if version is None or not version.docx_path:
        raise LookupError("DOCX этой версии не найден")
    return docx_response(
        version.docx_path,
        version.docx_sha256,
        f"ClinicOS-version-{version_number}.docx",
    )


@router.get("/{document_id}", summary="Карточка документа клиники и версии")
def get_document(
    document_id: UUID,
    session: SessionDep,
    principal: CurrentPrincipalDep,
) -> dict:
    document = _organization_document(session, document_id, principal.organization_id)
    return document_json(session, document)


def _organization_document(session: SessionDep, document_id: UUID, organization_id: UUID):
    document = session.scalar(
        select(ClinicDocumentRow).where(
            ClinicDocumentRow.id == document_id,
            ClinicDocumentRow.organization_id == organization_id,
        )
    )
    if document is None:
        raise LookupError("Документ клиники не найден")
    return document
