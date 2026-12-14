"""Replay saved 156-FZ and sanitized EstiLine material through the offline app workflow."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from api.presenters import proposal_json
from regulations import clinic_workflow
from regulations.application import check_source
from regulations.clinic_workflow import (
    decide_document_proposal,
    import_clinic_document,
    prepare_proposals_after_source_analysis,
)
from regulations.domain import PublicationKind, SourceBatch, SourcePublication
from regulations.infrastructure.document_processing import PdfText, process_candidate_document
from regulations.infrastructure.docx_files import build_standalone_docx, extract_docx_text
from regulations.infrastructure.models import (
    Base,
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    DocumentChangeProposalRow,
    LegalActRow,
    OrganizationRow,
    PublicationRow,
    SourceCheckRow,
    UserRow,
    WatchlistRow,
)
from regulations.infrastructure.repositories import SqlRegulationsRepository
from regulations.infrastructure.storage import FileArtifactStore

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "clinicos_demo.db"
PUBLICATION_ID = "0001202506240021"
PUBLICATION_URL = f"http://publication.pravo.gov.ru/document/{PUBLICATION_ID}"
ACT_152_ID = "2006-07-27-152"
ACT_156_ID = "2025-06-24-156"
ART_5_QUOTE = (
    "Согласие на обработку персональных данных должно быть оформлено отдельно от иных "
    "информации и (или) документов, которые подтверждает и (или) подписывает субъект "
    "персональных данных."
)
ART_7_QUOTE = "Статьи 2 и 5 настоящего Федерального закона вступают в силу с 1 сентября 2025 года."
CONSULTANT_ART_5 = (
    "https://www.consultant.ru/document/cons_doc_LAW_508287/"
    "1500545af6526db1dfa11aba44d4df42208a0b05/"
)
CONSULTANT_ART_9 = (
    "https://www.consultant.ru/document/cons_doc_LAW_61801/"
    "6c94959bc017ac80140621762d2ac59f6006b08c/"
)
CONSULTANT_ART_7 = (
    "https://www.consultant.ru/document/cons_doc_LAW_508287/"
    "be44309fac236577892f06a9350937633563ef3c/"
)
SANITIZED_DIR = ROOT / "local_tests" / "fixtures" / "estiline" / "llm_review"
PII_PATTERNS = (
    re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE),
    re.compile(r"(?:\+7|8)[\s(.-]*\d{3}[\s).-]*\d{3}[\s.-]*\d{2}[\s.-]*\d{2}"),
    re.compile(r"\b\d{3}[- ]?\d{3}[- ]?\d{3}[- ]?\d{2}\b"),
    re.compile(r"\b\d{4}\s+\d{6}\b"),
)
FULL_NAME_PATTERN = re.compile(
    r"\b[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}\b"
)
PATIENT_DETAIL_PATTERN = re.compile(
    r"\b(?:диагноз|жалобы|результаты анализов|лечение)\s*[:—-]\s*[^\n]{4,}",
    re.IGNORECASE,
)


class SavedPublicationSource:
    name = "pravo_archive"

    def __init__(self, pdf_bytes: bytes):
        self.pdf_bytes = pdf_bytes

    def fetch_publications(self, **_kwargs) -> SourceBatch:
        return SourceBatch(
            publications=(
                SourcePublication(
                    source_name=self.name,
                    external_id=PUBLICATION_ID,
                    kind=PublicationKind.AMENDMENT,
                    source_url=PUBLICATION_URL,
                    published_on=datetime(2025, 6, 24, tzinfo=UTC),
                    effective_on=None,
                    related_act_external_ids=(),
                    source_metadata={
                        "official_title": (
                            "Федеральный закон от 24.06.2025 № 156-ФЗ «О создании "
                            "многофункционального сервиса обмена информацией и о внесении "
                            "изменений в отдельные законодательные акты Российской Федерации»"
                        ),
                        "triage_status": "candidate",
                        "candidate_act_external_ids": [ACT_152_ID],
                        "document_fetched": True,
                        "replay_kind": "saved_historical_official_publication",
                    },
                    payload=self.pdf_bytes,
                ),
            ),
            coverage_state="not_reported",
            coverage_message="Один сохранённый исторический документ; live-покрытие не заявляется.",
        )


def load_saved_publication() -> tuple[bytes, str, str]:
    if not DB_PATH.is_file():
        raise FileNotFoundError(f"Локальная БД с сохранённой публикацией не найдена: {DB_PATH}")
    connection = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    try:
        row = connection.execute(
            """
            select v.original_path, v.content_sha256, a.official_source_url, v.source_url
            from legal_act_versions v
            join legal_acts a on a.id = v.act_id
            where a.external_id = ? and v.version_kind = 'initial_publication'
            order by v.retrieved_at desc limit 1
            """,
            (ACT_156_ID,),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        raise LookupError(
            "В локальной БД не найдена сохранённая первоначальная публикация № 156-ФЗ"
        )
    stored_path, expected_sha, official_url, download_url = row
    original_path = Path(stored_path)
    if not original_path.is_absolute():
        original_path = ROOT / original_path
    pdf_bytes = original_path.read_bytes()
    actual_sha = hashlib.sha256(pdf_bytes).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError("SHA-256 сохранённого оригинала № 156-ФЗ не совпадает с записью БД")
    if official_url.rstrip("/") != PUBLICATION_URL.rstrip("/"):
        raise ValueError("Локальная карточка № 156-ФЗ указывает на другой официальный документ")
    return pdf_bytes, actual_sha, official_url, download_url


def read_saved_extraction() -> tuple[str, str]:
    connection = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    try:
        row = connection.execute(
            """
            select v.text_content, v.original_path
            from legal_act_versions v join legal_acts a on a.id = v.act_id
            where a.external_id = ? and v.version_kind = 'initial_publication'
            order by v.retrieved_at desc limit 1
            """,
            (ACT_156_ID,),
        ).fetchone()
    finally:
        connection.close()
    if row is None or not row[0]:
        raise LookupError("Для сохранённого PDF № 156-ФЗ нет извлечённого текста")
    return row[0], row[1]


def load_sanitized_documents() -> tuple[dict[str, str], dict[str, dict]]:
    manifest = json.loads((SANITIZED_DIR / "manifest.json").read_text(encoding="utf-8"))
    documents: dict[str, str] = {}
    checks: dict[str, dict] = {}
    for name in ("privacy_policy", "personal_data_consent"):
        path = SANITIZED_DIR / f"{name}.txt"
        raw_bytes = path.read_bytes()
        text = raw_bytes.decode("utf-8")
        manifest_entry = next(item for item in manifest["documents"] if item["file"] == path.name)
        actual_hash = hashlib.sha256(raw_bytes).hexdigest()
        if actual_hash != manifest_entry["redacted_sha256"]:
            raise ValueError(f"Хэш обезличенной копии {path.name} не совпадает с манифестом")
        matches = [pattern.search(text) is not None for pattern in PII_PATTERNS]
        full_name_found = FULL_NAME_PATTERN.search(text) is not None
        patient_detail_found = PATIENT_DETAIL_PATTERN.search(text) is not None
        if any(matches):
            raise ValueError(f"Обезличенная копия {path.name} содержит распознанный идентификатор")
        if full_name_found or patient_detail_found:
            raise ValueError(
                f"Обезличенная копия {path.name} содержит вероятные пациентские сведения"
            )
        documents[name] = text.replace("\r\n", "\n")
        checks[name] = {
            "file": str(path.relative_to(ROOT)),
            "sha256": actual_hash,
            "manifest_match": True,
            "email_pattern": matches[0],
            "phone_pattern": matches[1],
            "snils_pattern": matches[2],
            "passport_pattern": matches[3],
            "full_name_pattern": full_name_found,
            "patient_detail_pattern": patient_detail_found,
            "patient_specific_record_found": full_name_found or patient_detail_found,
            "contains_general_health_data_provisions": bool(
                re.search(r"состояни[ея] здоровья|медицинск[а-я]+ документац", text, re.I)
            ),
        }
    return documents, checks


def build_catalog(session: Session) -> None:
    catalog = json.loads(
        (ROOT / "src" / "regulations" / "legal_act_catalog.json").read_text(encoding="utf-8")
    )["acts"]
    rows: dict[str, LegalActRow] = {}
    for item in catalog:
        adopted_on = date.fromisoformat(item["adopted_on"]) if item.get("adopted_on") else None
        row = LegalActRow(
            id=uuid4(),
            external_id=item["id"],
            title=item["official_title"],
            act_type=item.get("act_type"),
            number=item.get("number"),
            adopted_on=adopted_on,
            issuing_authority=item.get("issuing_authority"),
            jurisdiction=item.get("jurisdiction", "federal"),
            categories=item.get("categories", []),
            article_refs=item.get("article_refs", []),
            official_source_url=item.get("source_url"),
            legal_status=item.get("legal_status", "unknown"),
            verification_status=item.get("verification_status", "unverified"),
        )
        session.add(row)
        rows[item["id"]] = row
    session.flush()
    if len(rows) != 83:
        raise AssertionError(f"Ожидалось 83 карточки каталога в QA-копии, получено {len(rows)}")


def main() -> None:
    pdf_bytes, pdf_sha, official_url, download_url = load_saved_publication()
    saved_text, _ = read_saved_extraction()
    normalized_saved_text = " ".join(saved_text.replace("ё", "е").casefold().split())
    exact_article_quote_in_saved_text = (
        " ".join(ART_5_QUOTE.replace("ё", "е").casefold().split()) in normalized_saved_text
    )
    effective_date_quote_in_saved_text = (
        " ".join(ART_7_QUOTE.replace("ё", "е").casefold().split()) in normalized_saved_text
    )
    docs, privacy_checks = load_sanitized_documents()
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    report_dir = ROOT / "local_tests" / "reports" / f"estiline-156-offline-{timestamp}"
    report_dir.mkdir(parents=True, exist_ok=False)
    artifacts_dir = report_dir / "artifacts"
    artifacts_dir.mkdir()
    (artifacts_dir / "156-FZ-original.pdf").write_bytes(pdf_bytes)
    engine = create_engine(f"sqlite:///{(report_dir / 'clinicos-isolated.db').as_posix()}")
    Base.metadata.create_all(engine)
    store = FileArtifactStore(artifacts_dir / "content-addressed")
    source_pages = tuple(saved_text.split("\f"))
    now = datetime.now(UTC)
    org_id = uuid4()
    reviewer_id = uuid4()

    def source_change_analyzer(
        *,
        publication_title,
        publication_url,
        publication_id,
        candidate_acts,
        text,
        mentions,
        known_limitations,
    ):
        del text, mentions
        act = next((item for item in candidate_acts if item["external_id"] == ACT_152_ID), None)
        if act is None:
            raise AssertionError("При пустом watchlist карточка 152-ФЗ не попала из каталога")
        quotes = [
            {
                "quote": ART_5_QUOTE,
                "page": None,
                "source_url": CONSULTANT_ART_5,
                "corroborated_by": PUBLICATION_URL,
            },
            {
                "quote": ART_7_QUOTE,
                "page": None,
                "source_url": CONSULTANT_ART_7,
                "corroborated_by": PUBLICATION_URL,
            },
        ]
        return {
            "status": "needs_review",
            "affected_act_external_id": ACT_152_ID,
            "affected_act_title": act["title"],
            "change_nature": "amendment",
            "summary": (
                "Статья 5 Федерального закона № 156-ФЗ дополнила часть 1 статьи 9 "
                "Федерального закона № 152-ФЗ требованием оформлять согласие отдельно."
            ),
            "change_basis": (
                "Статья 5 № 156-ФЗ содержит точный текст добавленного предложения; "
                "пункт 2 статьи 7 устанавливает дату вступления статьи 5 в силу."
            ),
            "effective_on": "2025-09-01",
            "source_quotes": quotes,
            "source_facts": [
                {
                    "kind": "amendment",
                    "fact": (
                        "В часть 1 статьи 9 152-ФЗ добавлено правило об отдельном "
                        "оформлении согласия."
                    ),
                    "quote": ART_5_QUOTE,
                    "date": None,
                    "source_url": PUBLICATION_URL,
                    "corroboration_url": CONSULTANT_ART_5,
                    "exact_in_saved_ocr": exact_article_quote_in_saved_text,
                },
                {
                    "kind": "effective_date",
                    "fact": "Статья 5 № 156-ФЗ вступила в силу 1 сентября 2025 года.",
                    "quote": ART_7_QUOTE,
                    "date": "2025-09-01",
                    "source_url": PUBLICATION_URL,
                    "corroboration_url": CONSULTANT_ART_7,
                    "exact_in_saved_ocr": effective_date_quote_in_saved_text,
                },
            ],
            "historical_comparison": {
                "complete": False,
                "reason": (
                    "Изолированный сценарий проверяет только добавленное требование "
                    "части 1 статьи 9."
                ),
            },
            "known_limitations": [
                *known_limitations,
                (
                    "Сохранённый официальный PDF проверен по SHA-256; сохранённое OCR-извлечение "
                    "не воспроизводит дословно цитату статьи 5, поэтому цитата и дата "
                    "сверены по указанным страницам КонсультантПлюс."
                ),
                "Проверено только требование части 1 статьи 9; весь 152-ФЗ не помечен проверенным.",
            ],
        }

    combined_terms = "Условия оказания услуг: клиника оказывает услуги на основании договора."
    consent_fragment = (
        "Я даю согласие Оператору на обработку моих персональных данных для обработки "
        "обращения, обратной связи, записи и организации оказания услуг; согласие действует "
        "до достижения целей обработки либо до его отзыва."
    )
    combined_text = f"{combined_terms} {consent_fragment}"
    test_document_title = "ТЕСТОВЫЙ ОБРАЗЕЦ — объединённые условия и согласие (не документ клиники)"

    def document_impact_analyzer(_system, payload):
        doc_id = payload["document"]["id"]
        version_id = payload["document"]["version_id"]
        publication_id = payload["publication"]["id"]
        if doc_id == synthetic_document.external_key:
            return {
                "impact_status": "affected",
                "affected_act_external_id": ACT_152_ID,
                "publication_external_id": publication_id,
                "document_version_id": version_id,
                "change_basis_type": "confirmed_contradiction",
                "changed_provision": ART_5_QUOTE,
                "source_fact_indexes": [0],
                "document_excerpt": consent_fragment,
                "explanation": (
                    "Синтетический DOCX объединяет условия услуги и текст согласия "
                    "в одном подтверждаемом документе."
                ),
                "uncertainty_reason": "",
            }
        title = payload["document"]["title"]
        if "Согласие на обработку" in title:
            reason = (
                "Текст согласия содержится в самостоятельном файле, однако логика его "
                "предъявления и подписания на сайте/в клинике не проверялась."
            )
        else:
            reason = (
                "Политика отделена от формы согласия; фактическое поведение формы сайта "
                "и момент принятия согласия этим документом не устанавливаются."
            )
        return {
            "impact_status": "needs_review",
            "affected_act_external_id": ACT_152_ID,
            "publication_external_id": publication_id,
            "document_version_id": version_id,
            "change_basis_type": "none",
            "changed_provision": "",
            "source_fact_indexes": [],
            "document_excerpt": "",
            "explanation": reason,
            "uncertainty_reason": reason,
        }

    def split_proposal_analyzer(_system, payload):
        if payload["document_title"] != test_document_title:
            raise AssertionError("Proposal generator received a non-synthetic EstiLine document")
        return {
            "change_status": "requires_change",
            "change_basis_type": "confirmed_contradiction",
            "impact_summary": "Нужно отделить согласие от подтверждаемых условий оказания услуг.",
            "needs_review": True,
            "before_text": combined_text,
            "proposed_text": (f"{combined_terms} Согласие оформляется отдельным документом."),
            "rationale": (
                "Требование ч. 1 ст. 9 152-ФЗ в редакции, действующей с 01.09.2025: "
                "согласие оформляется отдельно от подтверждаемых документов."
            ),
            "source_quote_indexes": [0],
            "source_fact_indexes": [0],
            "additional_documents": [
                {
                    "operation_type": "split_document",
                    "title": "ТЕСТОВОЕ СОГЛАСИЕ — отдельный документ",
                    "content": f"Согласие на обработку персональных данных\n\n{consent_fragment}",
                    "source_fragment": consent_fragment,
                    "rationale": "Сохранить текст согласия в отдельном подписываемом документе.",
                    "source_fact_indexes": [0],
                }
            ],
        }

    # Keep every analysis stage inside ClinicOS while replacing only the paid client.
    clinic_workflow.openai_compatible_json = split_proposal_analyzer
    publication_id_holder: list[str] = []
    proposal_id_holder: list[str] = []
    synthetic_document = None
    with Session(engine) as session:
        build_catalog(session)
        session.add(
            OrganizationRow(id=org_id, name="Эстилайн — изолированный офлайн-тест", created_at=now)
        )
        session.add(
            UserRow(
                id=reviewer_id,
                organization_id=org_id,
                email="offline-reviewer@example.test",
                password_hash="offline-test-only",
                created_at=now,
            )
        )
        session.flush()
        if session.scalar(select(WatchlistRow.id)) is not None:
            raise AssertionError("Тестовое watchlist должно быть пустым")

        privacy = import_clinic_document(
            session,
            title="Политика обработки персональных данных (обезличенная контрольная копия)",
            organization_id=org_id,
            regulatory_act_external_ids=[ACT_152_ID],
            docx_bytes=build_standalone_docx(
                "Политика обработки персональных данных", docs["privacy_policy"]
            ),
            artifact_store=store,
        )
        consent = import_clinic_document(
            session,
            title="Согласие на обработку персональных данных (обезличенная контрольная копия)",
            organization_id=org_id,
            regulatory_act_external_ids=[ACT_152_ID],
            docx_bytes=build_standalone_docx(
                "Согласие на обработку персональных данных", docs["personal_data_consent"]
            ),
            artifact_store=store,
        )
        synthetic_document = import_clinic_document(
            session,
            title=test_document_title,
            organization_id=org_id,
            regulatory_act_external_ids=[ACT_152_ID],
            docx_bytes=build_standalone_docx(test_document_title, combined_text),
            artifact_store=store,
        )
        (artifacts_dir / "privacy-policy-control-copy.docx").write_bytes(
            Path(
                session.scalar(
                    select(ClinicDocumentVersionRow.docx_path).where(
                        ClinicDocumentVersionRow.document_id == privacy.id
                    )
                )
            ).read_bytes()
        )
        (artifacts_dir / "personal-data-consent-control-copy.docx").write_bytes(
            Path(
                session.scalar(
                    select(ClinicDocumentVersionRow.docx_path).where(
                        ClinicDocumentVersionRow.document_id == consent.id
                    )
                )
            ).read_bytes()
        )
        input_docx_path = artifacts_dir / "synthetic-combined-input.docx"
        input_docx_path.write_bytes(
            Path(
                session.scalar(
                    select(ClinicDocumentVersionRow.docx_path).where(
                        ClinicDocumentVersionRow.document_id == synthetic_document.id
                    )
                )
            ).read_bytes()
        )

        repository = SqlRegulationsRepository(session)
        source = SavedPublicationSource(pdf_bytes)

        def candidate_processor(
            *,
            path,
            source_metadata,
            watched_acts,
            publication_id,
            publication_url,
        ):
            return process_candidate_document(
                path=path,
                source_metadata=source_metadata,
                watched_acts=watched_acts,
                publication_id=publication_id,
                publication_url=publication_url,
                text_extractor=lambda _path: PdfText(
                    "saved_extract", "previously_saved_legal_act_version", source_pages
                ),
                change_analyzer=source_change_analyzer,
            )

        def publication_handler(publication_id):
            publication = session.get(PublicationRow, publication_id)
            if publication is None:
                raise AssertionError("Публикация не сохранилась до этапа оценки влияния")
            proposals = prepare_proposals_after_source_analysis(
                session,
                publication,
                store,
                organization_id=org_id,
                impact_analyzer=document_impact_analyzer,
            )
            proposal_id_holder.extend(str(proposal.id) for proposal in proposals)

        cursor_before = repository.last_coverage_through(source.name)
        first_check = check_source(
            repository,
            source,
            store,
            candidate_processor=candidate_processor,
            publication_handler=publication_handler,
        )
        session.flush()
        if first_check.publication_count != 1:
            raise AssertionError(f"Ожидалось сохранение одного исторического акта: {first_check}")
        publication = session.scalar(
            select(PublicationRow).where(PublicationRow.external_id == PUBLICATION_ID)
        )
        if publication is None:
            raise AssertionError("Публикация № 156-ФЗ отсутствует после прикладной обработки")
        publication_id_holder.append(str(publication.id))
        if len(proposal_id_holder) != 1:
            summary = {
                "proposal_count": len(proposal_id_holder),
                "analysis_status": publication.source_metadata.get("analysis_status"),
                "proposal_error": publication.source_metadata.get("document_proposal_error"),
                "impacts": [
                    {
                        "document": item.get("document_title"),
                        "status": item.get("impact_status"),
                        "reason": item.get("uncertainty_reason"),
                    }
                    for item in publication.source_metadata.get("document_impacts", [])
                ],
            }
            raise AssertionError(
                "Ожидалось ровно одно предложение: "
                + json.dumps(summary, ensure_ascii=False)
            )
        if session.scalar(select(func.count()).select_from(PublicationRow)) != 1:
            raise AssertionError("Повторный источник создал лишнюю публикацию")
        if session.scalar(select(func.count()).select_from(DocumentChangeProposalRow)) != 1:
            raise AssertionError("Повторная обработка создала лишнее предложение")

        source_again = check_source(
            repository,
            source,
            store,
            candidate_processor=candidate_processor,
            publication_handler=publication_handler,
        )
        if source_again.publication_count != 0:
            raise AssertionError("Повторный запуск должен пропустить уже сохранённую публикацию")
        cursor_after = repository.last_coverage_through(source.name)
        if cursor_after != cursor_before:
            raise AssertionError("Исторический replay не должен продвигать production-курсор")
        proposal = session.get(DocumentChangeProposalRow, UUID(proposal_id_holder[0]))
        if proposal is None or proposal.status != "pending":
            raise AssertionError("Синтетическое предложение не осталось в ожидании утверждения")
        pending_original = session.get(ClinicDocumentVersionRow, proposal.base_version_id)
        if pending_original is None or pending_original.docx_sha256 is None:
            raise AssertionError("Исходный DOCX не сохранился до утверждения")
        prepared_original = Path(proposal.prepared_docx_path).read_bytes()
        if extract_docx_text(prepared_original).count(consent_fragment) != 0:
            raise AssertionError("Текст согласия остался в проекте договора после разделения")
        if len(proposal.additional_outputs or []) != 1:
            raise AssertionError("В комплекте предложения отсутствует отдельное согласие")
        separate_output = proposal.additional_outputs[0]
        separate_docx = Path(separate_output["docx_path"]).read_bytes()
        if consent_fragment not in extract_docx_text(separate_docx):
            raise AssertionError("Отдельный проект согласия не сохранил исходный фрагмент")

        decided = decide_document_proposal(
            session,
            proposal.id,
            accept=True,
            decision_note="Принято только для проверки изолированного синтетического сценария.",
            decided_by_user_id=reviewer_id,
        )
        if decided is None or proposal.status != "accepted":
            raise AssertionError("Тестовое утверждение проекта не завершилось")
        session.flush()
        new_output_doc = session.scalar(
            select(ClinicDocumentRow).where(
                ClinicDocumentRow.external_key == f"proposal-{proposal.id}-output-1"
            )
        )
        if new_output_doc is None or new_output_doc.organization_id != org_id:
            raise AssertionError("Утверждённое согласие не создано в той же клинике")
        separate_version = session.scalar(
            select(ClinicDocumentVersionRow).where(
                ClinicDocumentVersionRow.document_id == new_output_doc.id
            )
        )
        if separate_version is None or separate_version.version_number != 1:
            raise AssertionError("Не создана версия отдельного согласия")
        if proposal.decided_by_user_id != reviewer_id or proposal.decided_at is None:
            raise AssertionError("Решение не сохранило пользователя и время")

        impacts = publication.source_metadata.get("document_impacts", [])
        impact_by_key = {item["document_external_key"]: item for item in impacts}
        privacy_key = privacy.external_key
        consent_key = consent.external_key
        synthetic_key = synthetic_document.external_key
        if impact_by_key[privacy_key]["impact_status"] != "needs_review":
            raise AssertionError(
                "Политика должна остаться needs_review из-за непроверенной формы сайта"
            )
        if impact_by_key[consent_key]["impact_status"] != "needs_review":
            raise AssertionError(
                "Форма согласия должна остаться needs_review по способу предъявления"
            )
        if impact_by_key[synthetic_key]["impact_status"] != "affected":
            raise AssertionError("Объединённый тестовый DOCX не получил affected")

        service_version = session.scalar(
            select(ClinicDocumentVersionRow)
            .where(ClinicDocumentVersionRow.document_id == synthetic_document.id)
            .order_by(ClinicDocumentVersionRow.version_number.desc())
        )
        if service_version is None or service_version.version_number != 2:
            raise AssertionError("Принятие не создало вторую версию исходного документа")
        (artifacts_dir / "synthetic-service-terms-approved-v2.docx").write_bytes(
            Path(service_version.docx_path).read_bytes()
        )
        (artifacts_dir / "synthetic-separate-consent-approved-v1.docx").write_bytes(
            Path(separate_version.docx_path).read_bytes()
        )
        (artifacts_dir / "synthetic-service-terms-pending.docx").write_bytes(prepared_original)
        (artifacts_dir / "synthetic-separate-consent-pending.docx").write_bytes(separate_docx)

        report = {
            "scenario": "offline_saved_156_fz_replay",
            "generated_at": datetime.now(UTC).isoformat(),
            "isolated_database": str((report_dir / "clinicos-isolated.db").relative_to(ROOT)),
            "watchlist_count": session.scalar(select(func.count()).select_from(WatchlistRow)),
            "catalog_count": session.scalar(select(func.count()).select_from(LegalActRow)),
            "publication": {
                "external_id": PUBLICATION_ID,
                "source_url": PUBLICATION_URL,
                "pdf_download_source": download_url,
                "saved_pdf_copy": str((artifacts_dir / "156-FZ-original.pdf").relative_to(ROOT)),
                "sha256": pdf_sha,
                "sha_matches_saved_database": True,
                "initial_check_registered": first_check.publication_count == 1,
                "repeat_check_registered": source_again.publication_count,
                "cursor_before": cursor_before.isoformat() if cursor_before else None,
                "cursor_after": cursor_after.isoformat() if cursor_after else None,
                "source_checks_saved": session.scalar(
                    select(func.count()).select_from(SourceCheckRow)
                ),
                "source_mode": "saved historical official publication; no live fetch",
                "cursor_changed": cursor_after != cursor_before,
            },
            "legal_verification": {
                "amendment": "156-ФЗ ст. 5 дополнила ч. 1 ст. 9 закона 152-ФЗ",
                "effective_on": "2025-09-01",
                "current_requirement_scope": "только ч. 1 ст. 9 152-ФЗ",
                "whole_152_fz_marked_verified": False,
                "current_edition": "редакция 152-ФЗ от 26.07.2026 на странице КонсультантПлюс",
                "later_changes_affecting_requirement": (
                    "На текущей странице ст. 9 требование сохранено; в отметке об изменениях "
                    "части 1 указаны 266-ФЗ и 156-ФЗ, более поздняя редакция этой части не указана."
                ),
                    "saved_ocr_contains_exact_article5_quote": exact_article_quote_in_saved_text,
                    "saved_ocr_contains_exact_effective_date": effective_date_quote_in_saved_text,
                "corroboration_urls": [CONSULTANT_ART_5, CONSULTANT_ART_7, CONSULTANT_ART_9],
            },
            "privacy_preflight": privacy_checks,
            "llm_requests": 0,
            "workflow": {
                "first_publications_registered": first_check.publication_count,
                "second_publications_registered": source_again.publication_count,
                "proposal_count_after_repeat": 1,
                "scenario_a_policy_status": impact_by_key[privacy_key]["impact_status"],
                "scenario_a_policy_text_assessment": (
                    "не содержит требования совместно подписать политику как согласие; "
                    "текстовую правку не предлагали"
                ),
                "scenario_a_policy_reason": impact_by_key[privacy_key]["uncertainty_reason"],
                "scenario_a_consent_status": impact_by_key[consent_key]["impact_status"],
                "scenario_a_consent_text_assessment": (
                    "согласие оформлено отдельным текстом; по тексту изменение уже учтено, "
                    "новую редакцию не предлагали"
                ),
                "scenario_a_consent_reason": impact_by_key[consent_key]["uncertainty_reason"],
                "scenario_b_status": impact_by_key[synthetic_key]["impact_status"],
                "proposal_status": proposal.status,
                "proposal_decision_user_id": str(proposal.decided_by_user_id),
                "proposal_decided_at": proposal.decided_at.isoformat(),
                "original_document_versions": 2,
                "separate_document_versions": 1,
                "separate_document_id": str(new_output_doc.id),
            },
            "change_operations": proposal_json(session, proposal)["change_operations"],
            "required_non_text_actions": [
                "Проверить, что форма сайта и бумажная процедура предъявляют и фиксируют "
                "согласие отдельно от условий оказания услуг."
            ],
            "outputs": {
                "original_policy_input": (
                    "local_tests/fixtures/estiline/llm_review/privacy_policy.txt"
                ),
                "original_consent_input": (
                    "local_tests/fixtures/estiline/llm_review/personal_data_consent.txt"
                ),
                "synthetic_input_docx": str(input_docx_path.relative_to(ROOT)),
                "pending_service_terms_docx": str(
                    (artifacts_dir / "synthetic-service-terms-pending.docx").relative_to(ROOT)
                ),
                "pending_separate_consent_docx": str(
                    (artifacts_dir / "synthetic-separate-consent-pending.docx").relative_to(ROOT)
                ),
                "approved_service_terms_docx": str(
                    (artifacts_dir / "synthetic-service-terms-approved-v2.docx").relative_to(ROOT)
                ),
                "approved_separate_consent_docx": str(
                    (artifacts_dir / "synthetic-separate-consent-approved-v1.docx").relative_to(
                        ROOT
                    )
                ),
            },
        }
        (report_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (report_dir / "was-stalo-osnovanie.md").write_text(
            "\n".join(
                [
                    "# Результат офлайн-актуализации (синтетический сценарий)",
                    "",
                    "Документ помечен как тестовый; это не историческая версия ООО «Эстилайн».",
                    "",
                    "| До | После утверждения | Основание |",
                    "|---|---|---|",
                    (
                        f"| В одном DOCX: {combined_terms} {consent_fragment} | "
                        f"Документ условий: {combined_terms} Отдельное согласие: "
                        f"{consent_fragment} | Часть 1 статьи 9 152-ФЗ, изменена "
                        f"статьёй 5 156-ФЗ; действует с 01.09.2025. {CONSULTANT_ART_5} |"
                    ),
                    "",
                    "Дополнительное действие: проверить раздельное предъявление и подтверждение "
                    "согласия в фактической форме сайта и в клинике. Этот сценарий не проверял "
                    "операционную реализацию и не устанавливает соответствие клиники в целом.",
                    "",
                    (
                        "Решение применено только к тестовой базе. Исходные EstiLine-файлы "
                        "не изменялись."
                    ),
                ]
            ),
            encoding="utf-8",
        )
        session.commit()
    engine.dispose()
    print(
        json.dumps(
            {"report": str((report_dir / "report.json").relative_to(ROOT))}, ensure_ascii=False
        )
    )


if __name__ == "__main__":
    main()
