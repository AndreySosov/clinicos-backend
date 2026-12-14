"""Capped, resumable real-LLM replay for the saved EstiLine/156-FZ QA scenario."""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import replay_estiline_156_offline as saved  # noqa: E402

from config import get_settings, load_environment  # noqa: E402
from regulations import clinic_workflow  # noqa: E402
from regulations.application import check_source  # noqa: E402
from regulations.clinic_workflow import (  # noqa: E402
    assess_document_impacts,
    decide_document_proposal,
    import_clinic_document,
    prepare_proposals_after_source_analysis,
)
from regulations.domain import PublicationKind, SourceBatch, SourcePublication  # noqa: E402
from regulations.infrastructure import document_processing  # noqa: E402
from regulations.infrastructure.document_processing import (  # noqa: E402
    PdfText,
    analyze_with_llm,
    process_candidate_document,
    safe_processing_error,
)
from regulations.infrastructure.docx_files import (  # noqa: E402
    build_standalone_docx,
    extract_docx_text,
)
from regulations.infrastructure.models import (  # noqa: E402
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
from regulations.infrastructure.repositories import SqlRegulationsRepository  # noqa: E402
from regulations.infrastructure.storage import FileArtifactStore  # noqa: E402

# The earlier six-attempt budget is exhausted. This continuation is separately
# capped at two provider attempts: one impact review and, only if eligible, one
# proposal plan.
MAX_REQUESTS = 2
PRIOR_ATTEMPTS = 6
PRIOR_CONNECTION_FAILURE_ATTEMPTS = 1
PRIOR_INVALID_RESPONSE_ATTEMPTS = 1
PRIOR_SUCCESSFUL_PUBLICATION_ATTEMPTS = 1
PRIOR_HTTP_400_ATTEMPTS = 2
PRIOR_SUCCESSFUL_IMPACT_ATTEMPTS = 1
EXPECTED_MODEL = "gpt-6.1-sol"
SOURCE_ID = saved.PUBLICATION_ID
SOURCE_URL = saved.PUBLICATION_URL
CHECKED_ON = datetime.now(UTC).date().isoformat()
SOURCE_APPENDIX = (
    "SUPPLEMENTAL VERIFIED LEGAL TEXT — NOT OCR OF THE SAVED PDF.\n"
    f"Checked on: {CHECKED_ON}.\n\n"
    "Federal Law 156-FZ, Article 5; ConsultantPlus:\n"
    f"{saved.CONSULTANT_ART_5}\n{saved.ART_5_QUOTE}\n\n"
    "Federal Law 156-FZ, Article 7, paragraph 2; ConsultantPlus:\n"
    f"{saved.CONSULTANT_ART_7}\n{saved.ART_7_QUOTE}"
)
ARTICLE_9_PRE_CHANGE = (
    "Субъект персональных данных принимает решение о предоставлении его персональных данных "
    "и дает согласие на их обработку свободно, своей волей и в своем интересе. "
    "Согласие на обработку персональных данных должно быть конкретным, предметным, "
    "информированным, сознательным и однозначным. Согласие на обработку персональных данных "
    "может быть дано субъектом персональных данных или его представителем в любой позволяющей "
    "подтвердить факт его получения форме, если иное не установлено федеральным законом. "
    "В случае получения согласия на обработку персональных данных от представителя субъекта "
    "персональных данных полномочия данного представителя на дачу согласия от имени субъекта "
    "персональных данных проверяются оператором."
)
ARTICLE_9_ADDED_SENTENCE = (
    "Согласие на обработку персональных данных должно быть оформлено отдельно от иных "
    "информации и (или) документов, которые подтверждает и (или) подписывает субъект "
    "персональных данных."
)
ARTICLE_9_AFTER_CHANGE = (
    ARTICLE_9_PRE_CHANGE.replace(
        " В случае получения согласия на обработку персональных данных от представителя",
        f" {ARTICLE_9_ADDED_SENTENCE} В случае получения согласия на обработку "
        "персональных данных от представителя",
        1,
    )
)
VERIFIED_REQUIREMENT_CONTEXT = {
    "act": "Федеральный закон от 27.07.2006 № 152-ФЗ «О персональных данных»",
    "provision": "часть 1 статьи 9",
    "previous_text": ARTICLE_9_PRE_CHANGE,
    "new_text": ARTICLE_9_AFTER_CHANGE,
    "added_sentence": ARTICLE_9_ADDED_SENTENCE,
    "amending_act": "Федеральный закон от 24.06.2025 № 156-ФЗ, статья 5",
    "effective_on": "2025-09-01",
    "sources": [
        "https://npcdp.moscow/files/act/152fz.pdf",
        "https://www.consultant.ru/document/cons_doc_LAW_61801/6c94959bc017ac80140621762d2ac59f6006b08c/",
        "https://www.consultant.ru/document/cons_doc_LAW_508287/1500545af6526db1dfa11aba44d4df42208a0b05/",
        "https://www.consultant.ru/document/cons_doc_LAW_508287/be44309fac236577892f06a9350937633563ef3c/",
        SOURCE_URL,
    ],
    "scope": (
        "Проверено текстовое изменение только части 1 статьи 9 и дату его вступления в силу. "
        "Это не подтверждает актуальность всего 152-ФЗ и не является заключением о применимости "
        "иных требований закона. Предыдущий текст взят из редакции 152-ФЗ от 28.02.2025 "
        "(сохранённая копия КонсультантПлюс от 13.08.2025); новую формулировку и дату сверили "
        "по статье 5 и статье 7 закона № 156-ФЗ и консолидированному тексту статьи 9."
    ),
}
SYNTHETIC_FACTUAL_CONTEXT = [
    "Это исключительно синтетический контрольный сценарий, не сведения об ООО «Эстилайн».",
    "Документ используется по состоянию на 11.12.2026.",
    (
        "Пациенту предъявляется единый документ с условиями оказания услуг и согласием "
        "на обработку персональных данных."
    ),
    "Пациент подписывает единый документ одной подписью.",
    "Отдельный документ согласия не оформляется.",
    "Самостоятельного действия пациента по подтверждению отдельного согласия нет.",
    (
        "Для рассматриваемой обработки персональных данных клиника использует согласие "
        "как правовое основание."
    ),
]


class OneSavedPublicationSource:
    name = "pravo_archive"

    def __init__(self, pdf_bytes: bytes):
        self._source = saved.SavedPublicationSource(pdf_bytes)

    def fetch_publications(self, **kwargs):
        batch = self._source.fetch_publications(**kwargs)
        # Candidate acts must come from catalog references detected in the saved
        # text, not from the offline fixture's prefilled expected target.
        publication = batch.publications[0]
        metadata = dict(publication.source_metadata)
        metadata.pop("candidate_act_external_ids", None)
        metadata.pop("prefilter_candidate_act_external_ids", None)
        return SourceBatch(
            publications=(
                SourcePublication(
                    source_name=publication.source_name,
                    external_id=publication.external_id,
                    kind=PublicationKind.AMENDMENT,
                    source_url=publication.source_url,
                    published_on=publication.published_on,
                    effective_on=publication.effective_on,
                    related_act_external_ids=(),
                    source_metadata=metadata,
                    payload=publication.payload,
                ),
            ),
            coverage_state=batch.coverage_state,
            coverage_message=batch.coverage_message,
        )


def _activate_configuration() -> dict:
    load_environment()
    if not os.getenv("LLM_MODEL", "").strip():
        os.environ["LLM_MODEL"] = EXPECTED_MODEL
    settings = get_settings()
    if settings.llm_model != EXPECTED_MODEL:
        raise RuntimeError("Configured model differs from the previously verified model")
    if not settings.llm_api_key:
        raise RuntimeError("LLM_API_KEY is not available in the current process")
    return {
        "model": settings.llm_model,
        "provider_host": (
            "api.openai.com"
            if "api.openai.com" in settings.llm_base_url
            else "configured provider"
        ),
    }


def _install_request_meter(
    artifacts_dir: Path, model_name: str
) -> tuple[list[dict], object, object]:
    calls: list[dict] = []
    original_openai_json = document_processing.openai_compatible_json
    original_urlopen = urllib.request.urlopen
    active_call: dict | None = None
    http_attempts = 0

    def measured_urlopen(request, *args, **kwargs):
        nonlocal http_attempts
        if http_attempts >= MAX_REQUESTS:
            raise RuntimeError("QA_PAID_HTTP_ATTEMPT_LIMIT_REACHED")
        http_attempts += 1
        if active_call is not None:
            active_call["http_attempts"] = active_call.get("http_attempts", 0) + 1
            try:
                request_payload = json.loads(request.data.decode("utf-8"))
                active_call["request_payload"] = {
                    key: request_payload[key]
                    for key in ("model", "messages", "response_format", "temperature")
                    if key in request_payload
                }
            except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
                active_call["request_payload"] = {"capture_error": "request body unavailable"}
        try:
            response = original_urlopen(request, *args, **kwargs)
        except urllib.error.HTTPError as error:
            try:
                error_body = error.read()
            except OSError:
                error_body = b""
            if active_call is not None:
                decoded_error = error_body.decode("utf-8", errors="replace")[:12000]
                try:
                    active_call["provider_error_response"] = json.loads(decoded_error)
                except json.JSONDecodeError:
                    active_call["provider_error_response"] = decoded_error or None
                active_call["http_status"] = error.code
            raise
        try:
            body = response.read()
        finally:
            response.close()
        try:
            payload = json.loads(body.decode("utf-8"))
            usage = payload.get("usage") or {}
            if active_call is not None:
                active_call["returned_model"] = payload.get("model")
                active_call["usage"] = {
                    key: usage[key]
                    for key in (
                        "prompt_tokens",
                        "completion_tokens",
                        "total_tokens",
                        "prompt_tokens_details",
                        "completion_tokens_details",
                        "cost",
                        "cost_details",
                    )
                    if key in usage
                }
                active_call["provider_response"] = {
                    "id": payload.get("id"),
                    "model": payload.get("model"),
                    "usage": active_call["usage"],
                    "choices": [
                        {
                            "finish_reason": choice.get("finish_reason"),
                            "message": {
                                "content": choice.get("message", {}).get("content"),
                                "refusal": choice.get("message", {}).get("refusal"),
                            },
                        }
                        for choice in payload.get("choices", [])
                    ],
                }
                if payload.get("choices"):
                    content = payload["choices"][0].get("message", {}).get("content")
                    active_call["extracted_content"] = content
                    if isinstance(content, str):
                        try:
                            active_call["provider_structured_response"] = json.loads(content)
                        except json.JSONDecodeError:
                            active_call["provider_structured_response"] = None
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            if active_call is not None:
                active_call["usage_unavailable"] = True
        return io.BytesIO(body)

    def measured_openai_json(system_prompt, user_payload, *, response_schema=None):
        nonlocal active_call
        if len(calls) >= MAX_REQUESTS:
            raise RuntimeError("QA_PAID_REQUEST_LIMIT_REACHED")
        active_call = {
            "number": len(calls) + 1,
            "started_at": datetime.now(UTC).isoformat(),
            "status": "started",
            "prompt_version": (
                document_processing.PUBLICATION_ANALYSIS_PROMPT_VERSION
                if "publication" in user_payload
                else "clinic-document-impact-v2"
                if "document" in user_payload
                else "clinic-document-proposal-v1"
            ),
            "schema_version": (
                document_processing.PUBLICATION_ANALYSIS_SCHEMA_VERSION
                if "publication" in user_payload
                else "clinic-impact-v1"
                if "document" in user_payload
                else "clinic-proposal-v1"
            ),
        }
        calls.append(active_call)
        started = time.monotonic()
        try:
            result = original_openai_json(
                system_prompt, user_payload, response_schema=response_schema
            )
            active_call["status"] = "succeeded"
            active_call["provider_json_extraction"] = "valid_json_object"
            active_call["provider_structured_response"] = result
            return result
        except Exception as exc:
            active_call["status"] = "failed"
            active_call["safe_error"] = safe_processing_error(exc)
            raise
        finally:
            active_call["duration_seconds"] = round(time.monotonic() - started, 3)
            active_call["finished_at"] = datetime.now(UTC).isoformat()
            diagnostics = {
                "model_requested": model_name,
                **active_call,
            }
            safe_number = diagnostics["number"]
            (artifacts_dir / f"llm-diagnostic-{safe_number:02d}.json").write_text(
                json.dumps(diagnostics, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            active_call = None

    urllib.request.urlopen = measured_urlopen
    document_processing.openai_compatible_json = measured_openai_json
    clinic_workflow.openai_compatible_json = measured_openai_json

    def restore():
        urllib.request.urlopen = original_urlopen
        document_processing.openai_compatible_json = original_openai_json
        clinic_workflow.openai_compatible_json = original_openai_json

    return calls, restore, lambda: http_attempts


def _map_external_citations(analysis: dict) -> dict:
    """Keep OCR page citations distinct from the supplemental legal reference."""
    for collection_name in ("source_quotes", "source_facts", "change_basis_evidence"):
        items = analysis.get(collection_name)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            quote = item.get("quote", "")
            if quote and saved.ART_5_QUOTE in quote:
                item.update(
                    {
                        "page": None,
                        "publication_url": saved.CONSULTANT_ART_5,
                        "source_url": saved.CONSULTANT_ART_5,
                        "corroborated_by": SOURCE_URL,
                        "source_kind": "supplemental_verified_legal_reference",
                    }
                )
            elif quote and saved.ART_7_QUOTE in quote:
                item.update(
                    {
                        "page": None,
                        "publication_url": saved.CONSULTANT_ART_7,
                        "source_url": saved.CONSULTANT_ART_7,
                        "corroborated_by": SOURCE_URL,
                        "source_kind": "supplemental_verified_legal_reference",
                    }
                )
    return analysis


def _eligible_for_proposal(impact: dict) -> bool:
    return (
        impact.get("impact_status") == "affected"
        and impact.get("change_basis_type")
        in {"confirmed_contradiction", "explicit_repealed_reference"}
        and bool(impact.get("confirmed_source_facts"))
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Офлайн-подготовленный QA replay для сохранённой публикации 156-ФЗ.",
        epilog=(
            "Предыдущий лимит 6 попыток исчерпан; дано ещё не более 2 попыток. "
            "Автоматических повторов нет. Для повтора ошибки используйте --resume-report-dir."
        ),
    )
    parser.add_argument(
        "--resume-report-dir",
        type=Path,
        help="Изолированный QA-отчёт с уже зарегистрированной публикацией; БД будет скопирована.",
    )
    parser.add_argument(
        "--refresh-synthetic-impact",
        action="store_true",
        help=(
            "Повторно проверить только синтетический документ с новыми фактами и основанием; "
            "анализ публикации не запускается. Требует --resume-report-dir."
        ),
    )
    args = parser.parse_args(argv)
    if args.refresh_synthetic_impact and not args.resume_report_dir:
        parser.error("--refresh-synthetic-impact требует --resume-report-dir")
    config = _activate_configuration()
    pdf_bytes, pdf_sha, official_url, download_url = saved.load_saved_publication()
    original_text, _ = saved.read_saved_extraction()
    docs, privacy_checks = saved.load_sanitized_documents()
    if any(
        any(
            value
            for name, value in checks.items()
            if name.endswith("_pattern") or name == "patient_specific_record_found"
        )
        for checks in privacy_checks.values()
    ):
        raise RuntimeError("Sanitized-source privacy preflight failed; no LLM request was sent")

    started = time.monotonic()
    report_time = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    report_dir = ROOT / "local_tests" / "reports" / f"estiline-156-real-llm-{report_time}"
    report_dir.mkdir(parents=True, exist_ok=False)
    artifacts_dir = report_dir / "artifacts"
    artifacts_dir.mkdir()
    (artifacts_dir / "156-FZ-original.pdf").write_bytes(pdf_bytes)
    appendix_path = artifacts_dir / "verified-source-appendix.txt"
    appendix_path.write_text(SOURCE_APPENDIX, encoding="utf-8")
    requirement_path = artifacts_dir / "verified-152-article9-change.json"
    requirement_path.write_text(
        json.dumps(VERIFIED_REQUIREMENT_CONTEXT, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    evidence_path = report_dir / "verified-legal-basis.md"
    evidence_path.write_text(
        "\n".join(
            [
                "# Проверенное нормативное основание",
                "",
                f"Дата проверки источников: {CHECKED_ON} (UTC).",
                "",
                "Сохранённый PDF 156-ФЗ проверен по SHA-256; сохранённое OCR не содержит "
                "точной цитаты статьи 5. Точная формулировка ниже взята из справочно-правовой "
                "системы и сверена с официальной публикацией; она не приписывается OCR.",
                "",
                f"> {saved.ART_5_QUOTE}",
                "",
                f"Источник статьи 5: {saved.CONSULTANT_ART_5}",
                f"Официальная публикация: {SOURCE_URL}",
                "",
                f"> {saved.ART_7_QUOTE}",
                "",
                f"Источник даты вступления в силу: {saved.CONSULTANT_ART_7}",
                "Действует с: 2025-09-01.",
                "",
                f"Актуальная справочная страница части 1 статьи 9: {saved.CONSULTANT_ART_9}",
                "## Текстовая дельта части 1 статьи 9",
                "",
                "Предыдущий текст — редакция 152-ФЗ от 28.02.2025, архивная копия "
                "КонсультантПлюс, сохранённая 13.08.2025:",
                "",
                f"> {ARTICLE_9_PRE_CHANGE}",
                "",
                "Статья 5 закона № 156-ФЗ дополнила часть 1 новым четвёртым предложением:",
                "",
                f"> {ARTICLE_9_ADDED_SENTENCE}",
                "",
                "В актуальном тексте это предложение стоит перед предложением о проверке "
                "полномочий представителя.",
                "Источники и полный текст сравнения сохранены в "
                f"`{requirement_path.relative_to(ROOT)}`.",
                "Проверено только это изменение части 1 статьи 9 и дата его вступления в силу; "
                "актуальность всего 152-ФЗ здесь не подтверждается.",
            ]
        ),
        encoding="utf-8",
    )

    target_db = report_dir / "clinicos-isolated.db"
    if args.resume_report_dir:
        source_db = args.resume_report_dir / "clinicos-isolated.db"
        if not source_db.is_file():
            raise RuntimeError("The selected isolated QA database does not exist")
        with sqlite3.connect(source_db) as source_connection, sqlite3.connect(
            target_db
        ) as target_connection:
            source_connection.backup(target_connection)
    engine = create_engine(f"sqlite:///{target_db.as_posix()}")
    Base.metadata.create_all(engine)
    artifact_store = FileArtifactStore(artifacts_dir / "content-addressed")
    act_pages = tuple(original_text.split("\f"))
    organization_ids = {"policy": uuid4(), "consent": uuid4(), "synthetic": uuid4()}
    doc_ids: dict[str, str] = {}
    doc_orgs: dict[str, UUID] = {}
    proposal_ids: list[UUID] = []
    llm_calls, restore_meter, http_attempt_count = _install_request_meter(
        artifacts_dir, config["model"]
    )
    source_check = None
    repeat_check = None
    cursor_before = cursor_after = None
    budget_stop = None
    proposal_checks: dict[str, dict] = {}
    reviewer_id = uuid4()
    synthetic_title = "ТЕСТОВЫЙ ОБРАЗЕЦ — объединённые условия и согласие (не документ клиники)"
    service_terms = "Условия оказания услуг: клиника оказывает услуги на основании договора."
    consent_fragment = (
        "Я даю согласие Оператору на обработку моих персональных данных для обработки "
        "обращения, обратной связи, записи и организации оказания услуг; согласие действует "
        "до достижения целей обработки либо до его отзыва."
    )
    synthetic_text = f"{service_terms} {consent_fragment}"

    def source_change_analyzer(**kwargs):
        supplement_page = "\f" + SOURCE_APPENDIX
        analyzed = analyze_with_llm(
            **{**kwargs, "text": kwargs["text"] + supplement_page},
        )
        return _map_external_citations(analyzed)

    def candidate_processor(
        *, path, source_metadata, watched_acts, publication_id, publication_url
    ):
        processed, state = process_candidate_document(
            path=path,
            source_metadata=source_metadata,
            watched_acts=watched_acts,
            publication_id=publication_id,
            publication_url=publication_url,
            text_extractor=lambda _path: PdfText(
                "saved_extract", "previously_saved_legal_act_version", act_pages
            ),
            change_analyzer=source_change_analyzer,
        )
        if llm_calls and "publication" in (llm_calls[-1].get("request_payload") or {}).get(
            "messages", [{}])[1].get("content", ""):
            llm_calls[-1]["application_validation"] = {
                "status": processed.get("analysis_status"),
                "error": processed.get("analysis_error"),
                "processing_state": state,
            }
        return processed, state

    with Session(engine) as session:
        if args.resume_report_dir:
            if session.scalar(select(func.count()).select_from(LegalActRow)) != 83:
                raise RuntimeError(
                    "Resume QA database does not contain the expected 83-act catalog"
                )
            organizations = list(session.scalars(select(OrganizationRow)))
            for key in organization_ids:
                match = next(
                    (
                        organization
                        for organization in organizations
                        if organization.name.endswith(
                            f"{key}; isolated legal impact run"
                        )
                    ),
                    None,
                )
                if match is None:
                    raise RuntimeError(f"Resume QA database is missing the {key} organization")
                organization_ids[key] = match.id
            reviewer = session.scalar(
                select(UserRow).where(UserRow.email == "qa-reviewer@example.test")
            )
            if reviewer is None:
                raise RuntimeError("Resume QA database is missing its isolated reviewer")
            reviewer_id = reviewer.id
            docs_by_key = {}
            for key, organization_id in organization_ids.items():
                document = session.scalar(
                    select(ClinicDocumentRow).where(
                        ClinicDocumentRow.organization_id == organization_id
                    )
                )
                if document is None:
                    raise RuntimeError(f"Resume QA database is missing the {key} document")
                docs_by_key[key] = document
            synthetic = docs_by_key["synthetic"]
        else:
            saved.build_catalog(session)
            for key, organization_id in organization_ids.items():
                session.add(
                    OrganizationRow(
                        id=organization_id,
                        name=f"QA — {key}; isolated legal impact run",
                        created_at=datetime.now(UTC),
                    )
                )
            session.add(
                UserRow(
                    id=reviewer_id,
                    organization_id=organization_ids["synthetic"],
                    email="qa-reviewer@example.test",
                    password_hash="qa-only-not-a-real-credential",
                    created_at=datetime.now(UTC),
                )
            )
            session.flush()
            policy = import_clinic_document(
                session,
                title="Политика обработки персональных данных (обезличенная QA-копия)",
                organization_id=organization_ids["policy"],
                regulatory_act_external_ids=[saved.ACT_152_ID],
                docx_bytes=build_standalone_docx(
                    "Политика обработки персональных данных", docs["privacy_policy"]
                ),
                artifact_store=artifact_store,
            )
            consent = import_clinic_document(
                session,
                title="Согласие на обработку персональных данных (обезличенная QA-копия)",
                organization_id=organization_ids["consent"],
                regulatory_act_external_ids=[saved.ACT_152_ID],
                docx_bytes=build_standalone_docx(
                    "Согласие на обработку персональных данных", docs["personal_data_consent"]
                ),
                artifact_store=artifact_store,
            )
            synthetic = import_clinic_document(
                session,
                title=synthetic_title,
                organization_id=organization_ids["synthetic"],
                regulatory_act_external_ids=[saved.ACT_152_ID],
                docx_bytes=build_standalone_docx(synthetic_title, synthetic_text),
                artifact_store=artifact_store,
            )
            docs_by_key = {"policy": policy, "consent": consent, "synthetic": synthetic}
        if session.scalar(select(WatchlistRow.id)) is not None:
            raise AssertionError("QA watchlist must remain empty")
        for key, document in docs_by_key.items():
            doc_ids[key] = str(document.id)
            doc_orgs[document.external_key] = document.organization_id
            source_version = session.scalar(
                select(ClinicDocumentVersionRow).where(
                    ClinicDocumentVersionRow.document_id == document.id
                )
            )
            Path(artifacts_dir / f"{key}-input.docx").write_bytes(
                Path(source_version.docx_path).read_bytes()
            )

        repository = SqlRegulationsRepository(session)
        source = OneSavedPublicationSource(pdf_bytes)
        cursor_before = repository.last_coverage_through(source.name)
        publication_holder: list[UUID] = []

        def publication_handler(publication_id):
            publication = session.get(PublicationRow, publication_id)
            if publication is None:
                raise RuntimeError("Publication was not persisted before impact analysis")
            publication_holder.append(publication.id)
            if publication.source_metadata.get("analysis_status") != "completed":
                return
            source_metadata = dict(publication.source_metadata)
            if source_metadata.get("impact_stage_completed"):
                proposal_checks.update(source_metadata.get("impact_by_document", {}))
                return
            proposal_checks.update(source_metadata.get("impact_by_document", {}))
            completed_impacts = set(source_metadata.get("impact_review_completed_for", []))
            completed_proposals = set(
                source_metadata.get("proposal_generation_completed_for", [])
            )
            for key in ("synthetic", "policy", "consent"):
                if key in completed_impacts:
                    continue
                reserved_proposal_calls = 1 if MAX_REQUESTS >= 2 else 0
                if len(llm_calls) >= MAX_REQUESTS - reserved_proposal_calls:
                    proposal_checks[key] = {"impact_status": "not_assessed_budget_reserved"}
                    continue
                document = docs_by_key[key]
                previous_call_count = len(llm_calls)
                try:
                    impacts = assess_document_impacts(
                        session,
                        publication,
                        organization_id=organization_ids[key],
                        synthetic_factual_context=(
                            SYNTHETIC_FACTUAL_CONTEXT if key == "synthetic" else None
                        ),
                        verified_requirement_context=(
                            VERIFIED_REQUIREMENT_CONTEXT if key == "synthetic" else None
                        ),
                    )
                    proposal_checks[key] = next(
                        (item for item in impacts if item.get("document_id") == str(document.id)),
                        {"impact_status": "not_assessed"},
                    )
                except Exception as exc:
                    proposal_checks[key] = {
                        "impact_status": "needs_review",
                        "uncertainty_reason": "Impact analysis failed; no proposal was prepared.",
                        "analysis_error": safe_processing_error(exc),
                    }
                source_metadata = dict(publication.source_metadata)
                source_metadata.setdefault("impact_by_document", {})[key] = proposal_checks[key]
                source_metadata.setdefault("impact_review_completed_for", []).append(key)
                publication.source_metadata = source_metadata
                session.commit()
                if len(llm_calls) > previous_call_count:
                    llm_calls[-1]["application_validation"] = {
                        "status": (
                            "failed"
                            if proposal_checks[key].get("analysis_error")
                            else "completed"
                        ),
                        "impact_result": proposal_checks[key],
                    }
            proposal_candidates = [
                key
                for key in ("synthetic",)
                if _eligible_for_proposal(proposal_checks.get(key, {}))
            ]
            if len(proposal_candidates) > MAX_REQUESTS - len(llm_calls):
                nonlocal budget_stop
                budget_stop = {
                    "reason": "confirmed proposal candidates exceed the remaining request budget",
                    "candidate_count": len(proposal_candidates),
                    "available_proposal_requests": MAX_REQUESTS - len(llm_calls),
                }
                return
            for key in proposal_candidates:
                if key in completed_proposals:
                    continue
                previous_call_count = len(llm_calls)
                proposals = prepare_proposals_after_source_analysis(
                    session,
                    publication,
                    artifact_store,
                    organization_id=organization_ids[key],
                )
                proposal_ids.extend(proposal.id for proposal in proposals)
                source_metadata = dict(publication.source_metadata)
                source_metadata.setdefault(
                    "proposal_generation_completed_for", []
                ).append(key)
                publication.source_metadata = source_metadata
                session.commit()
                if len(llm_calls) > previous_call_count:
                    llm_calls[-1]["application_validation"] = {
                        "status": "completed",
                        "proposals_created": len(proposals),
                    }
            source_metadata = dict(publication.source_metadata)
            source_metadata["impact_stage_completed"] = True
            publication.source_metadata = source_metadata
            session.commit()

        source_check = check_source(
            repository,
            source,
            artifact_store,
            candidate_processor=candidate_processor,
            publication_handler=publication_handler,
        )
        session.flush()
        publication = (
            session.get(PublicationRow, publication_holder[0]) if publication_holder else None
        )
        if publication is None:
            publication = session.scalar(
                select(PublicationRow).where(PublicationRow.external_id == SOURCE_ID)
            )
        if publication is None:
            raise RuntimeError("Saved publication was not registered in the QA database")

        publication.source_metadata = {
            **publication.source_metadata,
            "verified_requirement_context": VERIFIED_REQUIREMENT_CONTEXT,
        }
        session.commit()

        if publication.source_metadata.get("impact_stage_completed"):
            proposal_checks.update(publication.source_metadata.get("impact_by_document", {}))

        retry_result = None
        if (
            args.resume_report_dir
            and publication.source_metadata.get("analysis_status") != "completed"
        ):
            retried_metadata, retry_state = candidate_processor(
                path=Path(publication.artifact_path),
                source_metadata=dict(publication.source_metadata),
                watched_acts=repository.list_catalog_acts(),
                publication_id=publication.external_id or "",
                publication_url=publication.source_url or "",
            )
            publication.source_metadata = retried_metadata
            publication.processing_state = retry_state
            publication.link_state = "needs_review"
            retry_result = {
                "status": retried_metadata.get("analysis_status"),
                "error": retried_metadata.get("analysis_error"),
                "processing_state": retry_state,
            }
            session.flush()
            if retried_metadata.get("analysis_status") == "completed":
                session.commit()
                publication_handler(publication.id)
        elif (
            args.resume_report_dir
            and publication.source_metadata.get("analysis_status") == "completed"
            and (
                not publication.source_metadata.get("impact_stage_completed")
                or args.refresh_synthetic_impact
            )
        ):
            if args.refresh_synthetic_impact:
                source_metadata = dict(publication.source_metadata)
                impact_by_document = dict(source_metadata.get("impact_by_document", {}))
                impact_by_document.pop("synthetic", None)
                source_metadata["impact_by_document"] = impact_by_document
                source_metadata["impact_review_completed_for"] = [
                    key
                    for key in source_metadata.get("impact_review_completed_for", [])
                    if key != "synthetic"
                ]
                source_metadata["proposal_generation_completed_for"] = [
                    key
                    for key in source_metadata.get("proposal_generation_completed_for", [])
                    if key != "synthetic"
                ]
                synthetic_external_key = docs_by_key["synthetic"].external_key
                source_metadata["document_impacts"] = [
                    item
                    for item in source_metadata.get("document_impacts", [])
                    if item.get("document_external_key") != synthetic_external_key
                ]
                source_metadata["impact_stage_completed"] = False
                publication.source_metadata = source_metadata
                session.commit()
            publication_handler(publication.id)

        # Verify the repeat against the same isolated source; it must not create
        # another publication or consume another model request.
        repeat_check = check_source(
            repository,
            source,
            artifact_store,
            candidate_processor=candidate_processor,
            publication_handler=publication_handler,
        )
        cursor_after = repository.last_coverage_through(source.name)
        if repeat_check.publication_count != 0:
            raise AssertionError("Repeat replay created a duplicate publication")

        candidate_proposals = [
            key for key, impact in proposal_checks.items() if _eligible_for_proposal(impact)
        ]
        proposal_by_doc = {
            str(proposal.document_id): proposal
            for proposal in session.scalars(select(DocumentChangeProposalRow))
        }
        synthetic_proposal = proposal_by_doc.get(str(synthetic.id))
        quality_checks = {
            "synthetic_proposal_created": synthetic_proposal is not None,
            "synthetic_proposal_pending_before_review": bool(
                synthetic_proposal and synthetic_proposal.status == "pending"
            ),
            "synthetic_split_output_present": bool(
                synthetic_proposal and len(synthetic_proposal.additional_outputs or []) == 1
            ),
            "service_terms_preserved": False,
            "consent_removed_from_service_terms": False,
            "consent_preserved_in_separate_docx": False,
            "accepted_in_isolated_qa_db": False,
        }
        final_outputs: dict[str, str] = {}
        if synthetic_proposal and synthetic_proposal.prepared_docx_path:
            pending_service = Path(synthetic_proposal.prepared_docx_path).read_bytes()
            service_text = extract_docx_text(pending_service)
            quality_checks["service_terms_preserved"] = service_terms in service_text
            quality_checks["consent_removed_from_service_terms"] = (
                consent_fragment not in service_text
            )
            (artifacts_dir / "synthetic-service-terms-pending.docx").write_bytes(pending_service)
            final_outputs["pending_service_terms_docx"] = str(
                (artifacts_dir / "synthetic-service-terms-pending.docx").relative_to(ROOT)
            )
            if len(synthetic_proposal.additional_outputs or []) == 1:
                separate_meta = synthetic_proposal.additional_outputs[0]
                pending_consent = Path(separate_meta["docx_path"]).read_bytes()
                separate_text = extract_docx_text(pending_consent)
                quality_checks["consent_preserved_in_separate_docx"] = (
                    consent_fragment in separate_text
                )
                (artifacts_dir / "synthetic-separate-consent-pending.docx").write_bytes(
                    pending_consent
                )
                final_outputs["pending_separate_consent_docx"] = str(
                    (artifacts_dir / "synthetic-separate-consent-pending.docx").relative_to(ROOT)
                )
            checks_ok = all(
                quality_checks[name]
                for name in (
                    "service_terms_preserved",
                    "consent_removed_from_service_terms",
                    "consent_preserved_in_separate_docx",
                )
            )
            if (
                checks_ok
                and synthetic_proposal.status == "pending"
                and budget_stop is None
            ):
                decision = decide_document_proposal(
                    session,
                    synthetic_proposal.id,
                    accept=True,
                    decision_note=(
                        "Только синтетическая QA-проверка; не является "
                        "утверждением документа клиники."
                    ),
                    decided_by_user_id=reviewer_id,
                )
                session.flush()
                quality_checks["accepted_in_isolated_qa_db"] = bool(
                    decision and synthetic_proposal.status == "accepted"
                )
                if quality_checks["accepted_in_isolated_qa_db"]:
                    versions = list(
                        session.scalars(
                            select(ClinicDocumentVersionRow)
                            .where(ClinicDocumentVersionRow.document_id == synthetic.id)
                            .order_by(ClinicDocumentVersionRow.version_number)
                        )
                    )
                    if versions:
                        shutil.copyfile(
                            versions[-1].docx_path,
                            artifacts_dir / "synthetic-service-terms-approved-v2.docx",
                        )
                        final_outputs["approved_service_terms_docx"] = str(
                            (artifacts_dir / "synthetic-service-terms-approved-v2.docx")
                            .relative_to(ROOT)
                        )
                    output_doc = session.scalar(
                        select(ClinicDocumentRow).where(
                            ClinicDocumentRow.external_key
                            == f"proposal-{synthetic_proposal.id}-output-1"
                        )
                    )
                    if output_doc:
                        output_version = session.scalar(
                            select(ClinicDocumentVersionRow).where(
                                ClinicDocumentVersionRow.document_id == output_doc.id
                            )
                        )
                        if output_version:
                            shutil.copyfile(
                                output_version.docx_path,
                                artifacts_dir / "synthetic-separate-consent-approved-v1.docx",
                            )
                            final_outputs["approved_separate_consent_docx"] = str(
                                (artifacts_dir / "synthetic-separate-consent-approved-v1.docx")
                                .relative_to(ROOT)
                            )

        publication = session.get(PublicationRow, publication.id)
        session.flush()
        cursor_after = repository.last_coverage_through(source.name)
        request_usage = [item.get("usage", {}) for item in llm_calls]
        for item in llm_calls:
            diagnostic = {
                "diagnostic_schema": "clinicos-llm-qa-diagnostic-v1",
                "model_requested": config["model"],
                "prompt_version": item.get("prompt_version"),
                "schema_version": item.get("schema_version"),
                **item,
            }
            (artifacts_dir / f"llm-diagnostic-{item['number']:02d}.json").write_text(
                json.dumps(diagnostic, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        usage_totals = {
            key: sum(
                usage.get(key, 0)
                for usage in request_usage
                if isinstance(usage.get(key, 0), (int, float))
            )
            for key in ("prompt_tokens", "completion_tokens", "total_tokens", "cost")
        }
        cost_available = any("cost" in usage for usage in request_usage)
        if not cost_available:
            usage_totals["cost"] = None
        report = {
            "scenario": "real_llm_saved_156_fz_replay",
            "generated_at": datetime.now(UTC).isoformat(),
            "model": config["model"],
            "provider_host": config["provider_host"],
            "database": str((report_dir / "clinicos-isolated.db").relative_to(ROOT)),
            "watchlist_count": session.scalar(select(func.count()).select_from(WatchlistRow)),
            "catalog_count": session.scalar(select(func.count()).select_from(LegalActRow)),
            "privacy_preflight": privacy_checks,
            "source": {
                "external_id": SOURCE_ID,
                "source_url": official_url,
                "download_url": download_url,
                "saved_pdf_sha256": pdf_sha,
                "saved_pdf_copy": str((artifacts_dir / "156-FZ-original.pdf").relative_to(ROOT)),
                "ocr_page_count": len(act_pages),
                "article_5_exact_quote_in_ocr": saved.ART_5_QUOTE in original_text,
                "supplemental_citations_added_to_model_context": [
                    saved.CONSULTANT_ART_5,
                    saved.CONSULTANT_ART_7,
                ],
                "additional_reference_reviewed_but_not_sent_to_model": saved.CONSULTANT_ART_9,
                "supplemental_text_saved_separately": str(appendix_path.relative_to(ROOT)),
                "candidate_act_prefilled": False,
                "detected_act_mentions": publication.source_metadata.get(
                    "detected_act_mentions", []
                ),
                "analysis_status": publication.source_metadata.get("analysis_status"),
                "analysis_error": publication.source_metadata.get("analysis_error"),
                "proposal_generation_error": publication.source_metadata.get(
                    "document_proposal_error"
                ),
                "change_analysis": publication.source_metadata.get("change_analysis"),
                "impact_by_document": proposal_checks,
            },
            "llm": {
                "requests_attempted": len(llm_calls),
                "http_attempts": http_attempt_count(),
                "request_limit_this_run": MAX_REQUESTS,
                "task_authorized_request_limit": 8,
                "prior_attempts_before_this_run": PRIOR_ATTEMPTS,
                "prior_failed_connection_attempts": PRIOR_CONNECTION_FAILURE_ATTEMPTS,
                "prior_invalid_response_attempts": PRIOR_INVALID_RESPONSE_ATTEMPTS,
                "prior_successful_publication_analysis_attempts": (
                    PRIOR_SUCCESSFUL_PUBLICATION_ATTEMPTS
                ),
                "prior_successful_impact_attempts": PRIOR_SUCCESSFUL_IMPACT_ATTEMPTS,
                "prior_http_400_attempts": PRIOR_HTTP_400_ATTEMPTS,
                "task_total_attempts_including_prior_attempts": (
                    len(llm_calls) + PRIOR_ATTEMPTS
                ),
                "calls": llm_calls,
                "usage_totals": usage_totals,
                "cost_available": cost_available,
                "automatic_retries": 0,
                "elapsed_seconds": round(time.monotonic() - started, 3),
            },
            "run": {
                "first_publications_registered": source_check.publication_count,
                "existing_publication_retry": retry_result,
                "repeat_publications_registered": repeat_check.publication_count,
                "total_publications_in_qa_db": session.scalar(
                    select(func.count()).select_from(PublicationRow)
                ),
                "source_checks": session.scalar(select(func.count()).select_from(SourceCheckRow)),
                "cursor_before": cursor_before.isoformat() if cursor_before else None,
                "cursor_after": cursor_after.isoformat() if cursor_after else None,
                "cursor_unchanged": cursor_before == cursor_after,
                "proposal_candidate_documents": candidate_proposals,
                "proposal_count": session.scalar(
                    select(func.count()).select_from(DocumentChangeProposalRow)
                ),
                "request_budget_stop": budget_stop,
                "quality_checks": quality_checks,
                "proposal_decision": (
                    {
                        "status": synthetic_proposal.status,
                        "reviewer_id": str(synthetic_proposal.decided_by_user_id)
                        if synthetic_proposal.decided_by_user_id
                        else None,
                        "decided_at": synthetic_proposal.decided_at.isoformat()
                        if synthetic_proposal.decided_at
                        else None,
                    }
                    if synthetic_proposal
                    else None
                ),
                "outputs": final_outputs,
            },
            "verified_legal_basis": {
                "requirement": "152-ФЗ, ч. 1 ст. 9; amendment by 156-ФЗ, ст. 5",
                "effective_on": "2025-09-01",
                "checked_on": CHECKED_ON,
                "scope_limited_to_provision": True,
                "whole_152_fz_marked_verified": False,
                "evidence_report": str(requirement_path.relative_to(ROOT)),
                "text_comparison": VERIFIED_REQUIREMENT_CONTEXT,
            },
            "synthetic_factual_context": SYNTHETIC_FACTUAL_CONTEXT,
        }
        (report_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if synthetic_proposal:
            before = synthetic_proposal.before_text
            after = synthetic_proposal.proposed_text
            basis = synthetic_proposal.rationale
            quote_basis = synthetic_proposal.source_excerpt
            separate_output = next(
                (
                    item
                    for item in (synthetic_proposal.additional_outputs or [])
                    if item.get("operation_type") == "split_document"
                ),
                None,
            )
            separate_before = separate_output.get("source_fragment", "") if separate_output else ""
            separate_after = separate_output.get("content", "") if separate_output else ""
        else:
            before = after = basis = "Предложение не было подготовлено моделью."
            quote_basis = []
            separate_before = separate_after = ""
        (report_dir / "was-stalo-osnovanie.md").write_text(
            "\n".join(
                [
                    "# Реальный LLM-прогон: было / стало / основание",
                    "",
                    f"Модель: `{config['model']}`. Запросов: {len(llm_calls)} из {MAX_REQUESTS}.",
                    "Обезличенные входы и синтетический DOCX обрабатывались только в QA-БД.",
                    "",
                    "## Политика и согласие «Эстилайн»",
                    "",
                    (
                        f"- Политика: `"
                        f"{proposal_checks.get('policy', {}).get('impact_status', 'не оценена')}` "
                        "— "
                        f"{proposal_checks.get('policy', {}).get('impact_summary', '')}"
                    ),
                    (
                        f"- Согласие: `"
                        f"{proposal_checks.get('consent', {}).get('impact_status', 'не оценено')}` "
                        "— "
                        f"{proposal_checks.get('consent', {}).get('impact_summary', '')}"
                    ),
                    "- Документы «Эстилайн» в этом прогоне не анализировались; модель получила "
                    "только заданные факты синтетического QA-сценария.",
                    "",
                    "## Синтетический объединённый документ",
                    "",
                    "| Было | Стало | Основание |",
                    "|---|---|---|",
                    (
                        f"| {before} | {after} | "
                        f"{basis} {quote_basis} |"
                    ),
                    "",
                    "### Отдельное согласие",
                    "",
                    f"- Выделенный фрагмент до разделения: {separate_before or 'не выделен'}",
                    f"- Содержание отдельной формы после разделения: "
                    f"{separate_after or 'не сформировано'}",
                    "",
                    "### Требуемые контрольные действия в синтетическом процессе",
                    "",
                    "- Предъявлять текст условий оказания услуг и форму согласия как "
                    "отдельные документы.",
                    "- Запрашивать отдельное подтверждение согласия; одна подпись под условиями "
                    "услуг не должна одновременно подтверждать согласие.",
                    "- Сохранять подтверждение, позволяющее установить версию текста и факт "
                    "отдельного действия пациента.",
                    "- Если согласие не предоставлено, не использовать его как основание "
                    "рассматриваемой обработки без проверки другого законного основания.",
                    "Это контрольные действия для заданного синтетического сценария, а не "
                    "подтверждение фактического процесса клиники.",
                    "",
                    "## Файлы",
                    "",
                    *[f"- `{key}`: `{value}`" for key, value in final_outputs.items()],
                    "",
                    "Утверждение выполнено только в изолированной QA-БД "
                    "и только для синтетического документа.",
                ]
            ),
            encoding="utf-8",
        )
        session.commit()
    engine.dispose()
    restore_meter()
    print(
        json.dumps(
            {"report": str((report_dir / "report.json").relative_to(ROOT))},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
