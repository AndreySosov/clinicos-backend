from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from regulations.infrastructure.document_processing import (
    find_act_mentions,
    openai_compatible_json,
    safe_processing_error,
)
from regulations.infrastructure.docx_files import (
    DocxError,
    build_demo_docx,
    extract_docx_text,
    replace_docx_fragment,
    validate_docx,
)
from regulations.infrastructure.models import (
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    DocumentChangeProposalRow,
    LegalActRow,
    OrganizationRow,
    PublicationRow,
    WatchlistRow,
)
from regulations.infrastructure.storage import FileArtifactStore

DEMO_ACT_ID = "0001202305120025"
DEMO_ACT_TITLE = (
    "Постановление Правительства Российской Федерации от 11.05.2023 № 736 "
    "Об утверждении Правил предоставления медицинскими организациями "
    "платных медицинских услуг и признании утратившими силу некоторых актов"
)
DEMO_DOCUMENT_KEY = "demo-paid-services-policy"
DEMO_DOCUMENT_TITLE = "Порядок клиники: платные медицинские услуги (демо)"
DEMO_DOCUMENT_TEXT = (
    "Внутренний проект клиники. Синтетический пример, без данных пациентов.\n\n"
    "Перед заключением договора администратор предоставляет потребителю полную "
    "информацию о платной медицинской услуге, её стоимости и условиях оказания.\n\n"
    "До начала обслуживания администратор знакомит потребителя с правилами "
    "оказания платных медицинских услуг и фиксирует факт ознакомления."
)
DEFAULT_ORGANIZATION_ID = UUID("00000000-0000-0000-0000-000000000001")


class ProposalConflictError(RuntimeError):
    """The document changed after a proposal was prepared or already decided."""


def seed_demo_data(
    session: Session, artifact_store: FileArtifactStore
) -> tuple[LegalActRow, ClinicDocumentRow]:
    if session.get(OrganizationRow, DEFAULT_ORGANIZATION_ID) is None:
        session.add(
            OrganizationRow(
                id=DEFAULT_ORGANIZATION_ID,
                name="ClinicOS Demo",
                created_at=datetime.now(UTC),
            )
        )
        session.flush()
    act = session.scalar(select(LegalActRow).where(LegalActRow.external_id == DEMO_ACT_ID))
    if act is None:
        act = LegalActRow(id=uuid4(), external_id=DEMO_ACT_ID, title=DEMO_ACT_TITLE)
        session.add(act)
        session.flush()
    watch = session.scalar(select(WatchlistRow).where(WatchlistRow.act_id == act.id))
    if watch is None:
        session.add(WatchlistRow(id=uuid4(), act_id=act.id, enabled=True))
    elif not watch.enabled:
        watch.enabled = True

    document = session.scalar(
        select(ClinicDocumentRow).where(ClinicDocumentRow.external_key == DEMO_DOCUMENT_KEY)
    )
    if document is None:
        document = ClinicDocumentRow(
            id=uuid4(),
            organization_id=DEFAULT_ORGANIZATION_ID,
            external_key=DEMO_DOCUMENT_KEY,
            title=DEMO_DOCUMENT_TITLE,
            topic_tags=["платные медицинские услуги", "договор", "потребитель"],
            regulatory_act_external_ids=[DEMO_ACT_ID],
            created_at=datetime.now(UTC),
        )
        session.add(document)
        session.flush()
        original_docx = build_demo_docx(document.title, DEMO_DOCUMENT_TEXT)
        text = extract_docx_text(original_docx)
        docx_hash = hashlib.sha256(original_docx).hexdigest()
        docx_path = artifact_store.put(original_docx, docx_hash)
        session.add(
            _new_version(
                document.id,
                1,
                text,
                "Исходный синтетический документ для демонстрации.",
                docx_path=str(docx_path),
                docx_sha256=docx_hash,
            )
        )
    else:
        current = _current_version(session, document.id)
        if current is not None and not current.docx_path:
            original_docx = build_demo_docx(document.title, current.content)
            current.content = extract_docx_text(original_docx)
            current.content_sha256 = hashlib.sha256(current.content.encode("utf-8")).hexdigest()
            docx_hash = hashlib.sha256(original_docx).hexdigest()
            docx_path = artifact_store.put(original_docx, docx_hash)
            current.docx_path = str(docx_path)
            current.docx_sha256 = docx_hash
    session.flush()
    return act, document


def import_clinic_document(
    session: Session,
    *,
    title: str,
    organization_id: UUID,
    regulatory_act_external_ids: list[str],
    docx_bytes: bytes,
    artifact_store: FileArtifactStore,
) -> ClinicDocumentRow:
    if not title.strip():
        raise ValueError("Укажите название документа")
    document_id = uuid4()
    generated_key = f"clinic-document-{document_id.hex}"
    validate_docx(docx_bytes)
    content = extract_docx_text(docx_bytes)
    if not content.strip():
        raise DocxError("В DOCX не найден текст документа")
    digest = hashlib.sha256(docx_bytes).hexdigest()
    artifact_path = artifact_store.put(docx_bytes, digest)
    document = ClinicDocumentRow(
        id=document_id,
        organization_id=organization_id,
        external_key=generated_key,
        title=title.strip(),
        topic_tags=[],
        regulatory_act_external_ids=regulatory_act_external_ids,
        created_at=datetime.now(UTC),
    )
    session.add(document)
    session.flush()
    session.add(
        _new_version(
            document.id,
            1,
            content,
            "Исходный DOCX загружен.",
            docx_path=str(artifact_path),
            docx_sha256=digest,
        )
    )
    session.flush()
    return document


def create_document_proposals(
    session: Session,
    publication: PublicationRow,
    artifact_store: FileArtifactStore,
    *,
    organization_id: UUID | None = None,
) -> list[DocumentChangeProposalRow]:
    metadata = publication.source_metadata
    analysis = metadata.get("change_analysis")
    if not isinstance(analysis, dict) or analysis.get("status") != "needs_review":
        raise RuntimeError("Для публикации нет завершённого анализа со статусом needs_review")
    act_external_id = analysis.get("affected_act_external_id")
    if not act_external_id:
        raise RuntimeError("Анализ не выбрал затронутый акт")
    source_quotes = analysis.get("source_quotes") or []
    if not source_quotes:
        raise RuntimeError("Анализ не содержит цитат первоисточника")

    documents_query = select(ClinicDocumentRow).where(ClinicDocumentRow.archived_at.is_(None))
    if organization_id is not None:
        documents_query = documents_query.where(
            ClinicDocumentRow.organization_id == organization_id
        )
    documents = list(session.scalars(documents_query.order_by(ClinicDocumentRow.title)))
    linked_documents = [
        document
        for document in documents
        if act_external_id in (document.regulatory_act_external_ids or [])
    ]
    if not linked_documents:
        return []

    proposals: list[DocumentChangeProposalRow] = []
    document_impacts = {
        item["document_external_key"]: item
        for item in metadata.get("document_impacts", [])
        if isinstance(item, dict) and item.get("document_external_key")
    }
    for document in linked_documents:
        existing = session.scalar(
            select(DocumentChangeProposalRow).where(
                DocumentChangeProposalRow.publication_id == publication.id,
                DocumentChangeProposalRow.document_id == document.id,
            )
        )
        if existing:
            if not existing.prepared_docx_path:
                base_version = session.get(ClinicDocumentVersionRow, existing.base_version_id)
                if base_version is None or not base_version.docx_path:
                    raise DocxError("Для исходной версии не сохранён DOCX")
                prepared = replace_docx_fragment(
                    Path(base_version.docx_path).read_bytes(),
                    existing.before_text,
                    existing.proposed_text,
                )
                digest = hashlib.sha256(prepared).hexdigest()
                existing.prepared_docx_path = str(artifact_store.put(prepared, digest))
                existing.prepared_docx_sha256 = digest
            proposals.append(existing)
            continue
        base_version = _current_version(session, document.id)
        if base_version is None:
            continue
        if not base_version.docx_path:
            raise DocxError("В исходной версии документа нет DOCX-файла")
        model_result = openai_compatible_json(
            "Ты предлагаешь локальную редакционную правку внутреннего документа клиники. "
            "Не утверждай юридический вывод и используй только приложенное основание.",
            {
                "schema": {
                    "change_status": "requires_change|potentially_affected|not_affected",
                    "change_basis_type": "confirmed_contradiction|explicit_repealed_reference|none",
                    "impact_summary": "why this document is or is not affected",
                    "before_text": "точная существующая подстрока документа",
                    "proposed_text": "новая редакция только этого фрагмента",
                    "rationale": "краткое основание по-русски",
                    "source_quote_indexes": [0],
                    "source_fact_indexes": [0],
                    "needs_review": True,
                },
                "rules": [
                    "Отвечай только JSON.",
                    "before_text должен дословно встречаться в document_text.",
                    "Не переписывай весь документ; предложи минимальный безопасный фрагмент.",
                    (
                        "Опирайся на source_facts, analysis и source_quotes; "
                        "не добавляй правовых фактов."
                    ),
                    (
                        "requires_change разрешён только при подтверждённом противоречии "
                        "или прямой устаревшей ссылке на отменённое положение."
                    ),
                    (
                        "Для прямой устаревшей ссылки before_text должен указывать изменённый "
                        "акт, а не только правила или законодательство в общем виде."
                    ),
                    (
                        "Общая фраза о правилах или действующем законодательстве не становится "
                        "устаревшей только из-за изменения конкретного акта."
                    ),
                    (
                        "Если документ относится к теме, но конфликт или устаревшая ссылка "
                        "не доказаны, верни potentially_affected и не предлагай текст."
                    ),
                    (
                        "При not_affected или potentially_affected оставь before_text "
                        "и proposed_text пустыми."
                    ),
                    (
                        "Каждое основание предложения привяжи к source_fact_indexes "
                        "и source_quote_indexes."
                    ),
                    (
                        "Не утверждай полноту сравнения с прежней редакцией, "
                        "если она не предоставлена."
                    ),
                    "Сохраняй исходный смысл там, где первоисточник не требует изменения.",
                    "Всегда устанавливай needs_review=true; человек проверяет каждое решение.",
                ],
                "publication": {
                    "id": publication.external_id,
                    "title": metadata.get("official_title", ""),
                    "url": publication.source_url,
                },
                "analysis": analysis,
                "document_title": document.title,
                "document_text": base_version.content,
                "source_facts": analysis.get("source_facts", []),
                "historical_comparison": analysis.get("historical_comparison", {
                    "complete": False,
                    "reason": "Историческая редакция акта не предоставлена.",
                }),
                "source_quotes": source_quotes,
                "known_limitations": [
                    "Текст изменяемого нормативного акта целиком не загружен.",
                    "Юридическая связь и влияние требуют проверки человеком.",
                ],
            },
        )
        legacy_impact_status = model_result.get("impact_status")
        change_status = model_result.get("change_status")
        if change_status is None:
            change_status = {
                "affected": "potentially_affected",
                "unclear": "potentially_affected",
                "not_affected": "not_affected",
            }.get(legacy_impact_status)
        impact_summary = model_result.get("impact_summary")
        if change_status not in {"requires_change", "potentially_affected", "not_affected"}:
            raise RuntimeError("LLM вернула неверный change_status")
        if model_result.get("needs_review") is not True:
            raise RuntimeError("LLM должна оставить результат со статусом needs_review")
        if not isinstance(impact_summary, str) or not impact_summary.strip():
            raise RuntimeError("LLM не объяснила влияние на внутренний документ")
        before_text = str(model_result.get("before_text", ""))
        proposed_text = str(model_result.get("proposed_text", ""))
        source_facts = analysis.get("source_facts", [])
        if not isinstance(source_facts, list):
            source_facts = []
        act_reference = {
            "external_id": act_external_id,
            "title": analysis.get("affected_act_title", ""),
        }
        has_specific_act_reference = bool(find_act_mentions(before_text, [act_reference]))
        if (
            legacy_impact_status == "affected"
            and before_text
            and not has_specific_act_reference
        ):
            change_status = "potentially_affected"
            impact_summary = (
                "Документ тематически связан с правилами платных услуг, но его фрагмент "
                "не ссылается на изменённый акт. Первоисточник не доказывает, что эта общая "
                "формулировка устарела; нужна проверка человеком."
            )
        fact_indexes = model_result.get("source_fact_indexes")
        has_cited_source_facts = (
            isinstance(fact_indexes, list)
            and bool(fact_indexes)
            and all(
                isinstance(index, int)
                and not isinstance(index, bool)
                and 0 <= index < len(source_facts)
                for index in fact_indexes
            )
        )
        basis_type = model_result.get("change_basis_type")
        if change_status == "requires_change" and not has_cited_source_facts:
            change_status = "potentially_affected"
            impact_summary = (
                f"{impact_summary.strip()} Основание не связано с проверенными фактами "
                "первоисточника; "
                "правка не подготовлена. Требуется проверка человеком."
            )
        if change_status == "requires_change" and basis_type == "explicit_repealed_reference":
            if not has_specific_act_reference:
                change_status = "potentially_affected"
                impact_summary = (
                    f"{impact_summary.strip()} В исходном фрагменте нет прямой ссылки "
                    "на отменённый "
                    "акт; общая формулировка не считается устаревшей. Требуется проверка человеком."
                )
        if change_status == "requires_change" and basis_type not in {
            "confirmed_contradiction",
            "explicit_repealed_reference",
        }:
            change_status = "potentially_affected"
            impact_summary = (
                f"{impact_summary.strip()} Модель не указала подтверждённый тип "
                "правового основания; "
                "правка не подготовлена. Требуется проверка человеком."
            )
        impact_status = "not_affected" if change_status == "not_affected" else "affected"
        if change_status != "requires_change":
            if legacy_impact_status == "affected" or before_text or proposed_text:
                impact_summary = (
                    f"{impact_summary.strip()} Черновой текст модели отброшен: "
                    "необходимость изменения "
                    "не подтверждена."
                )
            document_impacts[document.external_key] = {
                "document_external_key": document.external_key,
                "document_title": document.title,
                "impact_status": impact_status,
                "change_status": change_status,
                "impact_summary": impact_summary.strip(),
                "needs_review": True,
                "publication_url": publication.source_url,
                "source_facts": source_facts,
            }
            continue
        rationale = str(model_result.get("rationale", "")).strip()
        indexes = model_result.get("source_quote_indexes")
        if not before_text or before_text not in base_version.content:
            raise RuntimeError("LLM предложил фрагмент, которого нет в текущей версии документа")
        if not proposed_text.strip() or proposed_text == before_text:
            raise RuntimeError("LLM не предложила изменённый текст")
        if not rationale:
            raise RuntimeError("LLM не вернула основание предложения")
        if not isinstance(indexes, list) or not indexes:
            raise RuntimeError("LLM не связала предложение с цитатой первоисточника")
        if any(
            not isinstance(index, int) or isinstance(index, bool) or index < 0 for index in indexes
        ):
            raise RuntimeError("LLM вернула неверный номер цитаты")
        try:
            selected_quotes = [source_quotes[index] for index in indexes]
        except (IndexError, TypeError) as exc:
            raise RuntimeError("LLM вернула неверный номер цитаты") from exc

        try:
            prepared_docx = replace_docx_fragment(
                Path(base_version.docx_path).read_bytes(), before_text, proposed_text
            )
        except OSError as exc:
            raise DocxError("Не удалось прочитать исходный DOCX") from exc
        expected_content = base_version.content.replace(before_text, proposed_text, 1)
        if extract_docx_text(prepared_docx) != expected_content:
            raise DocxError("Текст подготовленного DOCX не совпал с ожидаемой редакцией")
        prepared_hash = hashlib.sha256(prepared_docx).hexdigest()
        prepared_path = artifact_store.put(prepared_docx, prepared_hash)

        proposal = DocumentChangeProposalRow(
            id=uuid4(),
            publication_id=publication.id,
            document_id=document.id,
            base_version_id=base_version.id,
            before_text=before_text,
            proposed_text=proposed_text,
            rationale=rationale,
            source_excerpt=selected_quotes,
            prepared_docx_path=str(prepared_path),
            prepared_docx_sha256=prepared_hash,
            status="pending",
            created_at=datetime.now(UTC),
        )
        session.add(proposal)
        session.flush()
        proposals.append(proposal)
        document_impacts[document.external_key] = {
            "document_external_key": document.external_key,
            "document_title": document.title,
            "impact_status": "affected",
            "change_status": "requires_change",
            "impact_summary": impact_summary.strip(),
            "needs_review": True,
            "publication_url": publication.source_url,
            "source_facts": source_facts,
        }
    impact_records = list(document_impacts.values())
    if impact_records != list(metadata.get("document_impacts", [])):
        publication.source_metadata = {**metadata, "document_impacts": impact_records}
    return proposals


def prepare_proposals_after_source_analysis(
    session: Session,
    publication: PublicationRow,
    artifact_store: FileArtifactStore,
    *,
    organization_id: UUID | None = None,
) -> list[DocumentChangeProposalRow]:
    """Automatically assess linked documents after a successful source analysis."""
    metadata = dict(publication.source_metadata)
    analysis = metadata.get("change_analysis")
    if (
        metadata.get("analysis_status") != "completed"
        or not isinstance(analysis, dict)
        or not analysis.get("affected_act_external_id")
    ):
        return []

    try:
        with session.begin_nested():
            proposals = create_document_proposals(
                session,
                publication,
                artifact_store,
                organization_id=organization_id,
            )
    except Exception as exc:
        metadata["document_proposal_error"] = safe_processing_error(exc)
        publication.source_metadata = metadata
        return []

    # create_document_proposals persists document_impacts on the publication.
    # Reload that updated JSON before clearing a previous error, or this wrapper
    # would overwrite and discard the impact results it just produced.
    metadata = dict(publication.source_metadata)
    metadata.pop("document_proposal_error", None)
    publication.source_metadata = metadata
    return proposals


def decide_document_proposal(
    session: Session,
    proposal_id,
    *,
    accept: bool,
    decision_note: str | None = None,
) -> ClinicDocumentVersionRow | None:
    proposal = session.get(DocumentChangeProposalRow, proposal_id)
    if proposal is None:
        raise LookupError("Предложение не найдено")
    if proposal.status != "pending":
        raise ProposalConflictError("Решение по предложению уже зарегистрировано")
    if not accept:
        proposal.status = "rejected"
        proposal.decided_at = datetime.now(UTC)
        proposal.decision_note = decision_note
        session.flush()
        return None

    current = _current_version(session, proposal.document_id)
    if current is None or current.id != proposal.base_version_id:
        raise ProposalConflictError("Документ изменился после подготовки предложения")
    start = current.content.find(proposal.before_text)
    if start < 0:
        raise ProposalConflictError("Исходный фрагмент предложения больше не найден")
    updated = (
        current.content[:start]
        + proposal.proposed_text
        + current.content[start + len(proposal.before_text) :]
    )
    if updated == current.content:
        raise ProposalConflictError("Принятие предложения не меняет документ")
    if not proposal.prepared_docx_path or not proposal.prepared_docx_sha256:
        raise DocxError("Подготовленный DOCX отсутствует; предложение не утверждено")
    try:
        prepared_docx = Path(proposal.prepared_docx_path).read_bytes()
        validate_docx(prepared_docx)
    except (OSError, DocxError) as exc:
        raise DocxError(
            "Подготовленный DOCX недоступен или повреждён; версия не утверждена"
        ) from exc
    prepared_hash = hashlib.sha256(prepared_docx).hexdigest()
    if prepared_hash != proposal.prepared_docx_sha256:
        raise DocxError("SHA-256 подготовленного DOCX не совпадает; версия не утверждена")
    if extract_docx_text(prepared_docx) != updated:
        raise DocxError("Содержимое DOCX не совпадает с новой текстовой версией")
    version = _new_version(
        proposal.document_id,
        current.version_number + 1,
        updated,
        proposal.rationale,
        docx_path=proposal.prepared_docx_path,
        docx_sha256=prepared_hash,
    )
    session.add(version)
    proposal.status = "accepted"
    proposal.decided_at = datetime.now(UTC)
    proposal.decision_note = decision_note
    session.flush()
    return version


def _current_version(session: Session, document_id) -> ClinicDocumentVersionRow | None:
    return session.scalar(
        select(ClinicDocumentVersionRow)
        .where(ClinicDocumentVersionRow.document_id == document_id)
        .order_by(ClinicDocumentVersionRow.version_number.desc())
        .limit(1)
    )


def _new_version(
    document_id,
    number: int,
    content: str,
    reason: str,
    *,
    docx_path: str | None = None,
    docx_sha256: str | None = None,
) -> ClinicDocumentVersionRow:
    return ClinicDocumentVersionRow(
        id=uuid4(),
        document_id=document_id,
        version_number=number,
        content=content,
        content_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        docx_path=docx_path,
        docx_sha256=docx_sha256,
        created_at=datetime.now(UTC),
        change_reason=reason,
    )
