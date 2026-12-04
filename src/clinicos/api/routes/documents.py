from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, File, Form, UploadFile
from sqlalchemy import select

from clinicos.api.dependencies import ArtifactStoreDep, SessionDep
from clinicos.api.presenters import document_json, docx_response
from clinicos.regulations.clinic_workflow import import_clinic_document
from clinicos.regulations.infrastructure.models import (
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    LegalActRow,
)

router = APIRouter(prefix="/api/documents", tags=["Документы клиники"])
_MAX_UPLOAD_BYTES = 20_000_000


@router.post("", status_code=201, summary="Загрузить исходный DOCX")
def create_document(
    title: Annotated[str, Form()],
    external_key: Annotated[str, Form()],
    document: Annotated[UploadFile, File()],
    session: SessionDep,
    artifact_store: ArtifactStoreDep,
    regulatory_act_external_ids: Annotated[str, Form()] = "",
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
        external_key=external_key,
        title=title,
        regulatory_act_external_ids=act_ids,
        docx_bytes=docx_bytes,
        artifact_store=artifact_store,
    )
    session.commit()
    return document_json(session, clinic_document)


@router.get("", summary="Список документов клиники")
def list_documents(session: SessionDep) -> list[dict]:
    documents = session.scalars(select(ClinicDocumentRow).order_by(ClinicDocumentRow.title))
    return [document_json(session, document, include_versions=False) for document in documents]


@router.get("/{document_id}/versions/{version_number}/docx", summary="Скачать версию DOCX")
def get_document_docx(
    document_id: UUID,
    version_number: int,
    session: SessionDep,
):
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(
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
def get_document(document_id: UUID, session: SessionDep) -> dict:
    document = session.get(ClinicDocumentRow, document_id)
    if document is None:
        raise LookupError("Документ клиники не найден")
    return document_json(session, document)
