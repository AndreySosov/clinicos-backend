from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import uvicorn
from dotenv import load_dotenv
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import main
from api.authentication import create_access_session
from regulations import clinic_workflow
from regulations.clinic_workflow import (
    DEFAULT_ORGANIZATION_ID,
    DEMO_ACT_ID,
    DEMO_ACT_TITLE,
    DEMO_DOCUMENT_TITLE,
    prepare_proposals_after_source_analysis,
    seed_demo_data,
)
from regulations.domain import LegalAct
from regulations.infrastructure import document_processing
from regulations.infrastructure.document_processing import (
    process_candidate_document,
)
from regulations.infrastructure.docx_files import build_demo_docx, extract_docx_text
from regulations.infrastructure.models import (
    Base,
    ClinicDocumentVersionRow,
    DocumentChangeProposalRow,
    OrganizationRow,
    PublicationRow,
    UserRow,
)
from regulations.infrastructure.storage import FileArtifactStore

CASE_659 = "0001202606010083"
CASE_736_TITLE = (
    "Постановление Правительства Российской Федерации от 11.05.2023 № 736 "
    "Об утверждении Правил предоставления медицинскими организациями платных медицинских услуг"
)
PDF_659 = Path(__file__).parent / "fixtures" / "legal_source" / f"{CASE_659}.pdf"
SOURCE_URL = f"http://publication.pravo.gov.ru/document/{CASE_659}"
_TEST_BEARER_TOKEN: str | None = None


def test_offline_e2e_pdf_to_http_approval_and_rejection(tmp_path, monkeypatch):
    """Use the saved official PDF and deterministic LLM responses without network calls."""
    repository_root = Path(__file__).resolve().parents[1]
    load_dotenv(repository_root / ".env", override=False)
    tessdata_dir = os.environ.get("CLINICOS_TESSDATA_DIR")
    if tessdata_dir and not Path(tessdata_dir).is_absolute():
        monkeypatch.setenv("CLINICOS_TESSDATA_DIR", str(repository_root / tessdata_dir))
    monkeypatch.setenv("CLINICOS_DATA_DIR", str(tmp_path))
    engine = create_engine(
        f"sqlite:///{tmp_path / 'offline-e2e.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    artifact_store = FileArtifactStore(tmp_path / "artifacts")
    original_bytes = PDF_659.read_bytes()
    original_digest = hashlib.sha256(original_bytes).hexdigest()
    original_pdf = artifact_store.put(original_bytes, original_digest)
    actual_llm_json = document_processing.openai_compatible_json

    def deterministic_change_analyzer(system_prompt, user_payload, **kwargs):
        mention = next(
            item
            for item in user_payload["detected_number_mentions"]
            if item["act_external_id"] == DEMO_ACT_ID and item["page"] == 18
        )
        return {
            "classification": "change_detected",
            "affected_act_external_id": DEMO_ACT_ID,
            "affected_act_title": DEMO_ACT_TITLE,
            "change_nature": "amendment",
            "summary": "Публикация № 659 утверждает изменения к акту № 736.",
            "change_basis": "Пункт 2 приложения содержит прямое положение об отмене Правил № 736.",
            "source_quotes": [{"quote": mention["quote"], "page": 18}],
            "source_facts": [
                {
                    "kind": "repealed_provision",
                    "fact": "Правила № 736 признаны утратившими силу.",
                    "quote": mention["quote"],
                    "page": 18,
                }
            ],
            "status": "needs_review",
        }

    monkeypatch.setattr(
        document_processing, "openai_compatible_json", deterministic_change_analyzer
    )

    proposal_call_count = 0

    def deterministic_proposal(system_prompt, payload):
        nonlocal proposal_call_count
        proposal_call_count += 1
        current_text = payload["document_text"]
        if "До начала обслуживания администратор знакомит потребителя с правилами" in current_text:
            before_text = next(
                paragraph
                for paragraph in current_text.split("\n\n")
                if paragraph.startswith("До начала обслуживания")
            )
            proposed_text = (
                "До начала обслуживания администратор знакомит потребителя с Правилами "
                "предоставления медицинскими организациями платных медицинских услуг, "
                "утверждёнными постановлением Правительства Российской Федерации "
                "от 30 мая 2026 г. № 659, и фиксирует факт ознакомления."
            )
        else:
            before_text = next(
                paragraph
                for paragraph in current_text.split("\n\n")
                if paragraph.startswith("Перед заключением договора")
            )
            proposed_text = before_text + " Дополнение для проверки человеком."
        return {
            "change_status": "requires_change",
            "change_basis_type": "confirmed_contradiction",
            "impact_summary": "Документ регулирует информирование перед платными услугами.",
            "needs_review": True,
            "before_text": before_text,
            "proposed_text": proposed_text,
            "rationale": (
                "Пункт 2 приложения к постановлению № 659 признаёт утратившими силу "
                "Правила, утверждённые постановлением № 736; сверьте порядок с новыми "
                "Правилами по первоисточнику."
            ),
            "source_quote_indexes": [0],
            "source_fact_indexes": [
                next(
                    index
                    for index, fact in enumerate(payload["source_facts"])
                    if fact["kind"] == "repealed_provision"
                )
            ],
        }

    def deterministic_impact(_system, payload):
        facts = payload["verified_source_facts"]
        fact = facts[0]
        excerpt = next(part for part in payload["document"]["text"].split("\n\n") if part.strip())
        return {
            "impact_status": "affected",
            "affected_act_external_id": payload["changed_act_external_id"],
            "publication_external_id": payload["publication"]["id"],
            "document_version_id": payload["document"]["version_id"],
            "change_basis_type": "confirmed_contradiction",
            "changed_provision": fact["quote"],
            "source_fact_indexes": [fact["index"]],
            "document_excerpt": excerpt,
            "explanation": "Offline synthetic positive impact.",
            "uncertainty_reason": "",
        }

    monkeypatch.setattr(clinic_workflow, "openai_compatible_json", deterministic_proposal)
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    with Session(engine) as session:
        act, document = seed_demo_data(session, artifact_store)
        organization = session.get(OrganizationRow, DEFAULT_ORGANIZATION_ID)
        assert organization is not None
        user = UserRow(
            id=uuid4(),
            organization_id=organization.id,
            email="offline-e2e@clinicos.local",
            password_hash="unused-in-test-session",
            is_active=True,
            created_at=datetime.now(UTC),
        )
        session.add(user)
        session.flush()
        global _TEST_BEARER_TOKEN
        _TEST_BEARER_TOKEN = create_access_session(session, user)
        publication = _publication(original_pdf, original_digest)
        session.add(publication)
        session.flush()
        metadata, processing_state = process_candidate_document(
            path=original_pdf,
            source_metadata=publication.source_metadata,
            watched_acts=[LegalAct(external_id=act.external_id, title=act.title)],
            publication_id=CASE_659,
            publication_url=SOURCE_URL,
        )
        publication.source_metadata = metadata
        publication.processing_state = processing_state
        publication.link_state = "needs_review"
        session.flush()

        assert metadata["text_extraction"]["status"] == "ocr_completed"
        assert metadata["text_extraction"]["page_count"] == 18
        assert any(
            mention["act_external_id"] == DEMO_ACT_ID and mention["page"] == 18
            for mention in metadata["detected_act_mentions"]
        )
        assert metadata["analysis_status"] == "completed", metadata.get("analysis_error")
        analysis = metadata["change_analysis"]
        assert analysis["status"] == "needs_review"
        assert analysis["source_quotes"][0]["page"] == 18
        assert analysis["source_quotes"][0]["publication_url"] == SOURCE_URL
        assert metadata["analysis_status"] == "completed"
        assert not metadata.get("analysis_error")

        proposals = prepare_proposals_after_source_analysis(
            session,
            publication,
            artifact_store,
            impact_analyzer=deterministic_impact,
        )
        assert len(proposals) == 1
        proposal = proposals[0]
        session.commit()
        proposal_id = proposal.id
        document_id = document.id
        source_publication_id = publication.id
        before_text = proposal.before_text
        proposed_text = proposal.proposed_text
        initial_text = session.scalar(
            select(ClinicDocumentVersionRow.content)
            .where(ClinicDocumentVersionRow.document_id == document.id)
            .order_by(ClinicDocumentVersionRow.version_number)
        )

    assert before_text in initial_text
    assert proposed_text != before_text
    assert proposal.rationale
    assert proposal.source_excerpt[0]["page"] == 18
    assert proposal.source_excerpt[0]["publication_url"] == SOURCE_URL
    assert proposal_call_count == 1

    port = _unused_port()
    server = uvicorn.Server(
        uvicorn.Config(
            main.create_app(engine),
            host="127.0.0.1",
            port=port,
            log_level="critical",
            access_log=False,
        )
    )
    server_thread = threading.Thread(
        target=server.run,
        daemon=True,
    )
    server_thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_for_http(base_url)
        root_response = _get_response(base_url)
        assert root_response.status == 200
        assert json.loads(root_response.read())["docs"] == "/docs"
        openapi = json.loads(_get(f"{base_url}/openapi.json"))
        assert "/api/proposals/{proposal_id}" in openapi["paths"]
        assert "/api/publications/{publication_id}" in openapi["paths"]
        assert "/api/documents" in openapi["paths"]
        assert _get_response(f"{base_url}/docs").status == 200
        api_rows = json.loads(_get(f"{base_url}/api/proposals"))
        assert api_rows[0]["id"] == str(proposal_id)
        assert api_rows[0]["status"] == "pending"
        assert api_rows[0]["document"]["title"] == DEMO_DOCUMENT_TITLE
        api_detail = json.loads(_get(f"{base_url}/api/proposals/{proposal_id}"))
        assert api_detail["before_text"] == before_text
        assert api_detail["source_excerpt"][0]["page"] == 18
        assert api_detail["prepared_docx_available"] is True
        assert api_detail["analysis_change_basis"]
        assert api_detail["known_limitations"]
        assert api_detail["document_impact"]["needs_review"] is True
        publication_api = json.loads(_get(f"{base_url}/api/publications/{source_publication_id}"))
        assert publication_api["analysis"]["change_basis"]
        assert publication_api["analysis"]["known_limitations"]
        assert publication_api["document_impacts"][0]["impact_status"] == "affected"
        assert publication_api["document_impacts"][0]["change_status"] == "requires_change"
        prepared_bytes = _get_bytes(f"{base_url}{api_detail['prepared_docx_url']}")
        prepared_text = extract_docx_text(prepared_bytes)
        assert proposed_text in prepared_text
        assert before_text not in prepared_text

        accept_response = _post_json(
            f"{base_url}/api/proposals/{proposal_id}/accept",
            {"decision_note": "Проверено сотрудником"},
        )
        assert accept_response.status == 200
        accepted_json = json.loads(accept_response.read())
        assert accepted_json["status"] == "accepted"
        assert accepted_json["decision_note"] == "Проверено сотрудником"
        accepted_detail = json.loads(_get(f"{base_url}/api/proposals/{proposal_id}"))
        document_detail = json.loads(_get(f"{base_url}/api/documents/{document_id}"))
        assert accepted_detail["status"] == "accepted"
        assert document_detail["current_version"] == 2
        assert proposed_text in document_detail["versions"][0]["content"]

        with Session(engine) as session:
            versions = list(
                session.scalars(
                    select(ClinicDocumentVersionRow)
                    .where(ClinicDocumentVersionRow.document_id == document_id)
                    .order_by(ClinicDocumentVersionRow.version_number)
                )
            )
            assert len(versions) == 2
            assert versions[0].content == initial_text
            assert versions[1].content.replace(proposed_text, before_text, 1) == initial_text
            assert (
                versions[1].content_sha256
                == hashlib.sha256(versions[1].content.encode("utf-8")).hexdigest()
            )
            assert versions[0].docx_path and versions[1].docx_path
            original_docx = Path(versions[0].docx_path).read_bytes()
            approved_docx = Path(versions[1].docx_path).read_bytes()
            assert versions[0].docx_sha256 == hashlib.sha256(original_docx).hexdigest()
            assert versions[1].docx_sha256 == hashlib.sha256(approved_docx).hexdigest()
            assert extract_docx_text(original_docx) == initial_text
            assert proposed_text in extract_docx_text(approved_docx)
            assert (
                extract_docx_text(approved_docx).replace(proposed_text, before_text, 1)
                == initial_text
            )
            assert Path(original_pdf).read_bytes() == original_bytes
            assert original_digest == hashlib.sha256(Path(original_pdf).read_bytes()).hexdigest()
            accepted_count = len(versions)

        downloaded_approved = _get_bytes(f"{base_url}{document_detail['versions'][0]['docx_url']}")
        assert downloaded_approved == approved_docx
        assert extract_docx_text(downloaded_approved) == versions[1].content

        repeated = _post_json(f"{base_url}/api/proposals/{proposal_id}/accept", {})
        assert repeated.status == 409
        with Session(engine) as session:
            assert (
                len(
                    list(
                        session.scalars(
                            select(ClinicDocumentVersionRow).where(
                                ClinicDocumentVersionRow.document_id == document_id
                            )
                        )
                    )
                )
                == accepted_count
            )

            rejected_publication = _publication(
                original_pdf,
                original_digest,
                external_id=f"offline-reject-{uuid4()}",
            )
            rejected_publication.source_metadata["change_analysis"] = analysis
            rejected_publication.source_metadata["analysis_status"] = "completed"
            session.add(rejected_publication)
            session.flush()
            rejected_proposal = prepare_proposals_after_source_analysis(
                session,
                rejected_publication,
                artifact_store,
                impact_analyzer=deterministic_impact,
            )[0]
            session.commit()
            rejected_id = rejected_proposal.id

        rejected_response = _post_json(
            f"{base_url}/api/proposals/{rejected_id}/reject",
            {"decision_note": "Оставить без изменения"},
        )
        assert rejected_response.status == 200
        with Session(engine) as session:
            rejected = session.get(DocumentChangeProposalRow, rejected_id)
            versions = list(
                session.scalars(
                    select(ClinicDocumentVersionRow)
                    .where(ClinicDocumentVersionRow.document_id == document_id)
                    .order_by(ClinicDocumentVersionRow.version_number)
                )
            )
            assert rejected.status == "rejected"
            assert rejected.decision_note == "Оставить без изменения"
            assert len(versions) == accepted_count
            approved_content = versions[-1].content

            invalid_publication = _publication(
                original_pdf,
                original_digest,
                external_id=f"offline-invalid-{uuid4()}",
            )
            invalid_publication.source_metadata["change_analysis"] = analysis
            invalid_publication.source_metadata["analysis_status"] = "completed"
            session.add(invalid_publication)
            session.flush()
            invalid_publication_id = invalid_publication.id

            monkeypatch.setattr(
                clinic_workflow,
                "openai_compatible_json",
                lambda *args, **kwargs: {
                    "change_status": "requires_change",
                    "change_basis_type": "confirmed_contradiction",
                    "impact_summary": "Тестовая правка требует проверки.",
                    "needs_review": True,
                    "before_text": "a fragment that is not present",
                    "proposed_text": "bad output",
                    "rationale": "no source connection",
                    "source_quote_indexes": [0],
                    "source_fact_indexes": [0],
                },
            )
            assert (
                prepare_proposals_after_source_analysis(
                    session,
                    invalid_publication,
                    artifact_store,
                    impact_analyzer=deterministic_impact,
                )
                == []
            )
            assert invalid_publication.source_metadata.get("document_proposal_error")
            assert (
                invalid_publication.source_metadata["document_impacts"][0]["impact_status"]
                == "affected"
            )
            session.commit()

        with Session(engine) as session:
            assert (
                session.scalar(
                    select(DocumentChangeProposalRow.id).where(
                        DocumentChangeProposalRow.publication_id == invalid_publication_id
                    )
                )
                is None
            )
            current_content = session.scalar(
                select(ClinicDocumentVersionRow.content)
                .where(ClinicDocumentVersionRow.document_id == document_id)
                .order_by(ClinicDocumentVersionRow.version_number.desc())
                .limit(1)
            )
            assert current_content == approved_content

        monkeypatch.setattr(document_processing, "openai_compatible_json", actual_llm_json)
        with Session(engine) as session:
            source_publication = session.get(PublicationRow, source_publication_id)
            error_metadata, error_state = process_candidate_document(
                path=Path(source_publication.artifact_path),
                source_metadata=source_publication.source_metadata,
                watched_acts=[LegalAct(external_id=DEMO_ACT_ID, title=CASE_736_TITLE)],
                publication_id=CASE_659,
                publication_url=SOURCE_URL,
            )
            assert error_state == "analysis_failed"
            assert error_metadata["analysis_error"]["message"] == (
                "Не задан LLM_API_KEY в конфигурации backend."
            )
            source_publication.source_metadata = error_metadata
            source_publication.processing_state = error_state
            session.commit()
        publication_response = json.loads(
            _get(f"{base_url}/api/publications/{source_publication_id}")
        )
        assert publication_response["analysis_status"] == "failed"
        assert publication_response["analysis_error_code"] == "LLM_API_KEY_MISSING"

        upload_bytes = build_demo_docx(
            "Загруженный синтетический документ",
            "Сохранить этот исходный абзац без изменений.",
        )
        upload_response = _post_multipart(
            f"{base_url}/api/documents",
            {
                "title": "Загруженный DOCX для проверки",
                "regulatory_act_external_ids": DEMO_ACT_ID,
            },
            "sample.docx",
            upload_bytes,
        )
        assert upload_response.status == 201
        uploaded_document = json.loads(upload_response.read())
        uploaded_id = UUID(uploaded_document["id"])
        assert uploaded_document["external_key"].startswith("clinic-document-")
        with Session(engine) as session:
            uploaded_version = session.scalar(
                select(ClinicDocumentVersionRow).where(
                    ClinicDocumentVersionRow.document_id == uploaded_id
                )
            )
            assert uploaded_version.docx_sha256 == hashlib.sha256(upload_bytes).hexdigest()
            assert Path(uploaded_version.docx_path).read_bytes() == upload_bytes
        uploaded_docx_url = uploaded_document["versions"][0]["docx_url"]
        assert _get_bytes(f"{base_url}{uploaded_docx_url}") == upload_bytes
    finally:
        server.should_exit = True
        server_thread.join(timeout=3)
        engine.dispose()
        _TEST_BEARER_TOKEN = None


def _publication(path: Path, digest: str, external_id: str = CASE_659) -> PublicationRow:
    return PublicationRow(
        id=uuid4(),
        source_name="pravo_archive",
        external_id=external_id,
        dedup_key=f"id:{external_id}",
        kind="amendment",
        link_state="needs_review",
        affected_act_id=None,
        source_url=SOURCE_URL,
        published_on=None,
        effective_on=None,
        artifact_sha256=digest,
        artifact_path=str(path),
        detected_at=datetime.now(UTC),
        processing_state="received",
        source_metadata={
            "official_title": "Постановление Правительства РФ от 30.05.2026 № 659",
            "candidate_act_external_ids": [DEMO_ACT_ID],
            "prefilter_scope": "incomplete",
        },
    )


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_http(base_url: str) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            _get(f"{base_url}/health")
            return
        except OSError:
            time.sleep(0.05)
    raise AssertionError("ClinicOS HTTP server did not start")


def _get(url: str) -> str:
    with urllib.request.urlopen(_authorized_request(url), timeout=5) as response:
        return response.read().decode("utf-8")


def _get_response(url: str):
    no_redirect = urllib.request.build_opener(_NoRedirect())
    try:
        return no_redirect.open(_authorized_request(url), timeout=5)
    except urllib.error.HTTPError as error:
        return error


def _get_bytes(url: str) -> bytes:
    with urllib.request.urlopen(_authorized_request(url), timeout=5) as response:
        return response.read()


def _post_json(url: str, values: dict[str, str]):
    request = urllib.request.Request(
        url,
        data=json.dumps(values).encode("utf-8"),
        headers=_auth_headers({"Content-Type": "application/json"}),
        method="POST",
    )
    no_redirect = urllib.request.build_opener(_NoRedirect())
    try:
        return no_redirect.open(request, timeout=5)
    except urllib.error.HTTPError as error:
        return error


def _post_multipart(url: str, fields: dict[str, str], filename: str, content: bytes):
    boundary = "----ClinicOSTestBoundary"
    chunks = []
    for name, value in fields.items():
        chunks.extend(
            [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                value.encode("utf-8"),
                b"\r\n",
            ]
        )
    chunks.extend(
        [
            f"--{boundary}\r\n".encode(),
            (
                f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'
            ).encode(),
            (
                b"Content-Type: application/vnd.openxmlformats-officedocument."
                b"wordprocessingml.document\r\n\r\n"
            ),
            content,
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
    )
    request = urllib.request.Request(
        url,
        data=b"".join(chunks),
        headers=_auth_headers({"Content-Type": f"multipart/form-data; boundary={boundary}"}),
        method="POST",
    )
    no_redirect = urllib.request.build_opener(_NoRedirect())
    try:
        return no_redirect.open(request, timeout=5)
    except urllib.error.HTTPError as error:
        return error


def _authorized_request(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers=_auth_headers())


def _auth_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    values = dict(headers or {})
    if _TEST_BEARER_TOKEN:
        values["Authorization"] = f"Bearer {_TEST_BEARER_TOKEN}"
    return values


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None
