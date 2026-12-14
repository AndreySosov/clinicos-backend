from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import threading
import time
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest
from uuid import uuid4
from zipfile import ZipFile

import uvicorn
from dotenv import load_dotenv
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import main
from regulations import clinic_workflow
from regulations.infrastructure import document_processing
from regulations.infrastructure.docx_files import extract_docx_text
from regulations.infrastructure.models import (
    AuthSessionRow,
    Base,
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    DocumentChangeProposalRow,
    LegalActRow,
    OrganizationRow,
    PublicationRow,
    UserRow,
    WatchlistRow,
)
from regulations.infrastructure.storage import FileArtifactStore

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PUBLICATION_ID = "0001202606010083"
PUBLICATION_URL = f"https://publication.pravo.gov.ru/document/{PUBLICATION_ID}"
ACT_ID = "0001202305120025"
ACT_TITLE = (
    "Постановление Правительства Российской Федерации от 11.05.2023 № 736 "
    "Об утверждении Правил предоставления медицинскими организациями платных медицинских услуг"
)
PDF_PATH = REPOSITORY_ROOT / "tests" / "fixtures" / "legal_source" / f"{PUBLICATION_ID}.pdf"
ANALYSIS_FIXTURE = (
    REPOSITORY_ROOT / "tests" / "fixtures" / "llm" / "verified_659_source_analysis.json"
)
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def test_positive_and_negative_change_scenarios_through_http_api(tmp_path, monkeypatch):
    """Use the saved official PDF and deterministic LLM answers through API decisions."""
    load_dotenv(REPOSITORY_ROOT / ".env", override=False)
    tessdata_dir = os.environ.get("CLINICOS_TESSDATA_DIR")
    if tessdata_dir and not Path(tessdata_dir).is_absolute():
        monkeypatch.setenv("CLINICOS_TESSDATA_DIR", str(REPOSITORY_ROOT / tessdata_dir))
    monkeypatch.setenv("CLINICOS_DATA_DIR", str(tmp_path / "data"))

    source_bytes = PDF_PATH.read_bytes()
    source_hash = hashlib.sha256(source_bytes).hexdigest()
    analysis_fixture = json.loads(ANALYSIS_FIXTURE.read_text(encoding="utf-8"))
    page_1 = "\n".join(
        evidence["quote"] for evidence in analysis_fixture["source_quotes"] if evidence["page"] == 1
    )
    page_18 = (
        "Изменения к постановлению Правительства Российской Федерации "
        "от 11 мая 2023 г. № 736\n"
        + next(
            evidence["quote"]
            for evidence in analysis_fixture["source_quotes"]
            if evidence["page"] == 18
        )
    )
    verified_source_excerpt = f"{page_1}" + "\f" * 17 + page_18
    analysis_calls = []
    monkeypatch.setattr(
        document_processing,
        "openai_compatible_json",
        lambda system, payload, **kwargs: analysis_calls.append(payload) or analysis_fixture,
    )
    mentions = document_processing.find_act_mentions(
        verified_source_excerpt, [{"external_id": ACT_ID, "title": ACT_TITLE}]
    )
    analysis = document_processing.analyze_with_llm(
        publication_title="Постановление Правительства РФ от 30.05.2026 № 659",
        publication_url=PUBLICATION_URL,
        publication_id=PUBLICATION_ID,
        candidate_acts=[{"external_id": ACT_ID, "title": ACT_TITLE}],
        text=verified_source_excerpt,
        mentions=mentions,
        known_limitations=[
            "Цитата № 736 сверена с изображением страницы 18 сохранённого PDF.",
            "Детерминированный тест использует выдержки страниц 1 и 18, не весь OCR-текст PDF.",
            "Полная историческая редакция Правил № 736 отсутствует; сравнение неполное.",
            "PDF распознан OCR; остальные распознанные фрагменты требуют проверки.",
        ],
    )
    assert len(analysis_calls) == 1
    assert analysis["status"] == "needs_review"
    assert analysis["affected_act_external_id"] == ACT_ID
    assert analysis["historical_comparison"]["complete"] is False
    assert all("пункта |" not in quote["quote"] for quote in analysis["source_quotes"])
    repealed_fact = next(
        fact for fact in analysis["source_facts"] if fact["kind"] == "repealed_provision"
    )
    approval_fact = next(
        fact for fact in analysis["source_facts"] if fact["kind"] == "approved_regulation"
    )
    effective_fact = next(
        fact
        for fact in analysis["source_facts"]
        if fact["kind"] == "effective_date" and fact.get("date") == "2026-09-01"
    )
    assert (
        "Правила предоставления медицинскими организациями платных медицинских услуг"
        in (repealed_fact["quote"])
    )
    assert "признать утратившими силу" in repealed_fact["quote"]
    assert "постановлением № 659" in approval_fact["fact"].lower()
    assert effective_fact["publication_url"] == PUBLICATION_URL

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    artifact_store = FileArtifactStore(tmp_path / "data" / "artifacts")
    stored_pdf = artifact_store.put(source_bytes, source_hash)
    access_token = "clinic-change-review-e2e-token"
    organization_id = uuid4()
    user_id = uuid4()
    with Session(engine) as session:
        session.add(
            OrganizationRow(
                id=organization_id,
                name="ClinicOS E2E",
                created_at=datetime.now(UTC),
            )
        )
        session.add(
            UserRow(
                id=user_id,
                organization_id=organization_id,
                email="e2e@clinicos.test",
                password_hash="unused-in-bearer-session-test",
                is_active=True,
                created_at=datetime.now(UTC),
            )
        )
        session.add(
            AuthSessionRow(
                id=uuid4(),
                user_id=user_id,
                token_sha256=hashlib.sha256(access_token.encode("utf-8")).hexdigest(),
                expires_at=None,
                revoked_at=None,
                created_at=datetime.now(UTC),
            )
        )
        act = LegalActRow(id=uuid4(), external_id=ACT_ID, title=ACT_TITLE)
        session.add(act)
        session.flush()
        session.add(WatchlistRow(id=uuid4(), act_id=act.id, enabled=True))
        publication = PublicationRow(
            id=uuid4(),
            source_name="pravo_archive",
            external_id=PUBLICATION_ID,
            dedup_key=f"id:{PUBLICATION_ID}",
            kind="amendment",
            link_state="needs_review",
            affected_act_id=None,
            source_url=PUBLICATION_URL,
            published_on=None,
            effective_on=None,
            artifact_sha256=source_hash,
            artifact_path=str(stored_pdf),
            detected_at=datetime.now(UTC),
            processing_state="needs_review",
            source_metadata={
                "official_title": "Постановление Правительства РФ от 30.05.2026 № 659",
                "analysis_status": "completed",
                "change_analysis": analysis,
                "prefilter_scope": "incomplete",
            },
        )
        session.add(publication)
        session.commit()
        publication_id = publication.id

    generic_text = (
        "Раздел 1. Общие положения.\n\n"
        "Перед началом обслуживания пациенту разъясняют порядок и правила "
        "предоставления платных медицинских услуг.\n\n"
        "Факт ознакомления фиксируется в медицинской документации клиники."
    )
    stale_reference = (
        "При оформлении договора сотрудник руководствуется Правилами предоставления "
        "медицинскими организациями платных медицинских услуг, утвержденными "
        "постановлением Правительства Российской Федерации от 11.05.2023 № 736."
    )
    replacement = (
        "При оформлении договора сотрудник руководствуется Правилами предоставления "
        "медицинскими организациями платных медицинских услуг, утвержденными "
        "постановлением Правительства Российской Федерации от 30.05.2026 № 659, "
        "вступающими в силу с 1 сентября 2026 г."
    )
    direct_text_accept = (
        "Раздел 1. Договор с пациентом.\n\n"
        f"{stale_reference}\n\n"
        "Ответственный администратор сохраняет отметку о выданном договоре."
    )
    direct_text_reject = (
        "Раздел 2. Подготовка договора.\n\n"
        f"{stale_reference}\n\n"
        "Сотрудник передаёт экземпляр пациенту до начала услуги."
    )
    document_inputs = {
        "negative-generic": (
            "Порядок информирования пациента о платных услугах",
            generic_text,
            "clinic_policy_general_rules.docx",
        ),
        "positive-accept": (
            "Регламент подготовки договора",
            direct_text_accept,
            "clinic_policy_direct_736_accept.docx",
        ),
        "positive-reject": (
            "Инструкция администратора договора",
            direct_text_reject,
            "clinic_policy_direct_736_reject.docx",
        ),
    }
    originals: dict[str, bytes] = {}
    ids: dict[str, str] = {}
    external_keys: dict[str, str] = {}
    with _LocalApiClient(main.create_app(engine), access_token) as client:
        available_acts_response = client.get("/api/documents/regulatory-acts")
        assert available_acts_response.status_code == 200
        available_acts = available_acts_response.json()
        assert available_acts == [{"external_id": ACT_ID, "title": ACT_TITLE}]
        selected_act_ids = [act["external_id"] for act in available_acts]
        for key, (title, text, fixture_name) in document_inputs.items():
            original = (REPOSITORY_ROOT / "tests" / "fixtures" / "docx" / fixture_name).read_bytes()
            originals[key] = original
            assert text in extract_docx_text(original)
            form_data = {
                "title": title,
            }
            if key != "negative-generic":
                form_data["regulatory_act_external_ids"] = ",".join(selected_act_ids)
            uploaded = client.post(
                "/api/documents",
                data=form_data,
                files={"document": (f"{key}.docx", original, DOCX_MIME)},
            )
            assert uploaded.status_code == 201, uploaded.text
            body = uploaded.json()
            ids[key] = body["id"]
            external_keys[key] = body["external_key"]
            assert external_keys[key].startswith("clinic-document-")
            if key == "negative-generic":
                assert body["regulatory_act_external_ids"] == []
            else:
                assert body["regulatory_act_external_ids"] == [ACT_ID]
            assert body["current_version"] == 1
            assert body["versions"][0]["docx_sha256"] == hashlib.sha256(original).hexdigest()
            assert client.get(body["versions"][0]["docx_url"]).content == original

        linked_later = client.put(
            f"/api/documents/{ids['negative-generic']}/regulatory-acts",
            json_payload={"regulatory_act_external_ids": selected_act_ids},
        )
        assert linked_later.status_code == 200, linked_later.text
        assert linked_later.json()["regulatory_act_external_ids"] == [ACT_ID]

        proposal_payloads = []
        impact_payloads = []

        def deterministic_proposal(system_prompt, payload):
            if "required_result" in payload:
                impact_payloads.append(payload)
                document = payload["document"]
                if "№ 736" not in document["text"]:
                    return {
                        "impact_status": "needs_review",
                        "affected_act_external_id": payload["changed_act_external_id"],
                        "publication_external_id": payload["publication"]["id"],
                        "document_version_id": document["version_id"],
                        "change_basis_type": "none",
                        "changed_provision": "",
                        "source_fact_indexes": [],
                        "document_excerpt": "",
                        "explanation": "Прямая связь влияния не подтверждена.",
                        "uncertainty_reason": "Требуется проверка человеком.",
                    }
                fact = next(
                    item
                    for item in payload["verified_source_facts"]
                    if item.get("kind") == "repealed_provision"
                )
                before = next(
                    paragraph
                    for paragraph in document["text"].split("\n\n")
                    if "№ 736" in paragraph
                )
                return {
                    "impact_status": "affected",
                    "affected_act_external_id": payload["changed_act_external_id"],
                    "publication_external_id": payload["publication"]["id"],
                    "document_version_id": document["version_id"],
                    "change_basis_type": "explicit_repealed_reference",
                    "changed_provision": fact["quote"],
                    "source_fact_indexes": [fact["index"]],
                    "document_excerpt": before,
                    "explanation": "Изменение отменяет прямо указанное в документе правило.",
                    "uncertainty_reason": "",
                }
            proposal_payloads.append(payload)
            content = payload["document_text"]
            if "№ 736" not in content:
                return {
                    "change_status": "potentially_affected",
                    "change_basis_type": "none",
                    "impact_summary": (
                        "Тема документа связана с платными услугами, но прямая ссылка "
                        "на изменённый акт или подтверждённое противоречие отсутствует."
                    ),
                    "needs_review": True,
                    "before_text": "",
                    "proposed_text": "",
                }

            before_text = next(
                paragraph for paragraph in content.split("\n\n") if "№ 736" in paragraph
            )
            fact_indexes = [
                index
                for index, fact in enumerate(payload["source_facts"])
                if fact.get("kind") in {"repealed_provision", "approved_regulation"}
                or (fact.get("kind") == "effective_date" and fact.get("date") == "2026-09-01")
            ]
            return {
                "change_status": "requires_change",
                "change_basis_type": "explicit_repealed_reference",
                "impact_summary": (
                    "Документ прямо ссылается на Правила № 736, признанные утратившими силу; "
                    "новые Правила утверждены постановлением № 659 и вступают в силу "
                    "1 сентября 2026 г. Требуется проверка человеком."
                ),
                "needs_review": True,
                "before_text": before_text,
                "proposed_text": replacement,
                "rationale": (
                    "На странице 18 постановления № 659 прежние Правила, утверждённые № 736, "
                    "признаны утратившими силу. Новые Правила утверждены на странице 1 и "
                    "постановление вступает в силу 1 сентября 2026 г.; проверьте применимость "
                    "и редакцию перед утверждением."
                ),
                "source_quote_indexes": [0],
                "source_fact_indexes": fact_indexes,
            }

        monkeypatch.setattr(clinic_workflow, "openai_compatible_json", deterministic_proposal)
        preparation = client.post(f"/api/publications/{publication_id}/proposals")
        assert preparation.status_code == 201, preparation.text
        proposals = preparation.json()
        assert len(proposals) == 2
        assert len(impact_payloads) == 3
        assert len(proposal_payloads) == 2

        negative = next(
            payload for payload in impact_payloads if "№ 736" not in payload["document"]["text"]
        )
        assert negative["verified_source_facts"]
        publication_detail = client.get(f"/api/publications/{publication_id}").json()
        negative_impact = next(
            item
            for item in publication_detail["document_impacts"]
            if item["document_external_key"] == external_keys["negative-generic"]
        )
        assert negative_impact["change_status"] == "potentially_affected"
        assert negative_impact["needs_review"] is True
        assert not any(
            proposal["document"]["id"] == ids["negative-generic"] for proposal in proposals
        )

        accepted_proposal = next(
            item for item in proposals if item["document"]["id"] == ids["positive-accept"]
        )
        rejected_proposal = next(
            item for item in proposals if item["document"]["id"] == ids["positive-reject"]
        )
        for proposal in (accepted_proposal, rejected_proposal):
            assert proposal["status"] == "pending"
            assert proposal["before_text"] == stale_reference
            assert proposal["proposed_text"] == replacement
            assert proposal["prepared_docx_available"] is True
            assert proposal["rationale"]
            assert proposal["document_impact"]["change_status"] == "requires_change"
            assert proposal["document_impact"]["needs_review"] is True
            assert proposal["source_excerpt"][0]["page"] == 18
            assert proposal["source_excerpt"][0]["publication_url"] == PUBLICATION_URL
            assert "признать утратившими силу" in proposal["source_excerpt"][0]["quote"]
            assert "пункта |" not in proposal["source_excerpt"][0]["quote"]

        accepted_id = accepted_proposal["id"]
        accepted_prepared = client.get(accepted_proposal["prepared_docx_url"])
        assert accepted_prepared.status_code == 200
        accepted_docx = accepted_prepared.content
        accepted_prepared_hash = hashlib.sha256(accepted_docx).hexdigest()
        export_directory = os.environ.get("CLINICOS_E2E_ARTIFACTS_DIR")
        if export_directory:
            output_path = Path(export_directory)
            output_path.mkdir(parents=True, exist_ok=True)
            (output_path / "clinic-policy-direct-736-candidate.docx").write_bytes(accepted_docx)
        assert accepted_docx != originals["positive-accept"]
        accepted_original_text = extract_docx_text(originals["positive-accept"])
        accepted_prepared_text = extract_docx_text(accepted_docx)
        assert accepted_prepared_text == accepted_original_text.replace(
            stale_reference, replacement, 1
        )
        assert "Ответственный администратор" in accepted_prepared_text
        assert _table_markup(originals["positive-accept"]) == _table_markup(accepted_docx)
        assert "пункта |".encode() not in accepted_docx

        accepted = client.post(
            f"/api/proposals/{accepted_id}/accept",
            json_payload={"decision_note": "Подтверждено тестовым проверяющим"},
        )
        assert accepted.status_code == 200
        assert accepted.json()["status"] == "accepted"
        assert accepted.json()["decided_by_user_id"] == str(user_id)
        accepted_document = client.get(f"/api/documents/{ids['positive-accept']}").json()
        assert accepted_document["current_version"] == 2
        version_1, version_2 = sorted(
            accepted_document["versions"], key=lambda version: version["version_number"]
        )
        assert version_1["docx_sha256"] == hashlib.sha256(originals["positive-accept"]).hexdigest()
        assert version_2["docx_sha256"] == accepted_prepared_hash
        downloaded_v1 = client.get(version_1["docx_url"])
        downloaded_v2 = client.get(version_2["docx_url"])
        assert downloaded_v1.content == originals["positive-accept"]
        assert downloaded_v2.content == accepted_docx
        if export_directory:
            (Path(export_directory) / "clinic-policy-direct-736-approved-v2.docx").write_bytes(
                downloaded_v2.content
            )
        assert extract_docx_text(downloaded_v2.content) == version_2["content"]
        assert (
            accepted_document["versions"][0]["content_sha256"]
            == hashlib.sha256(
                accepted_document["versions"][0]["content"].encode("utf-8")
            ).hexdigest()
        )

        duplicate_accept = client.post(f"/api/proposals/{accepted_id}/accept", json_payload={})
        assert duplicate_accept.status_code == 409
        assert client.get(f"/api/documents/{ids['positive-accept']}").json()["current_version"] == 2

        rejected_id = rejected_proposal["id"]
        rejected = client.post(
            f"/api/proposals/{rejected_id}/reject",
            json_payload={"decision_note": "Оставить документ без изменения"},
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"
        rejected_document = client.get(f"/api/documents/{ids['positive-reject']}").json()
        assert rejected_document["current_version"] == 1
        assert len(rejected_document["versions"]) == 1
        assert (
            client.get(rejected_document["versions"][0]["docx_url"]).content
            == originals["positive-reject"]
        )
        duplicate_reject = client.post(f"/api/proposals/{rejected_id}/reject", json_payload={})
        assert duplicate_reject.status_code == 409

    with Session(engine) as session:
        db_proposals = list(session.scalars(select(DocumentChangeProposalRow)))
        assert len(db_proposals) == 2
        assert {item.status for item in db_proposals} == {"accepted", "rejected"}
        accepted_document = session.scalar(
            select(ClinicDocumentRow).where(
                ClinicDocumentRow.external_key == external_keys["positive-accept"]
            )
        )
        rejected_document = session.scalar(
            select(ClinicDocumentRow).where(
                ClinicDocumentRow.external_key == external_keys["positive-reject"]
            )
        )
        negative_document = session.scalar(
            select(ClinicDocumentRow).where(
                ClinicDocumentRow.external_key == external_keys["negative-generic"]
            )
        )
        accepted_versions = list(
            session.scalars(
                select(ClinicDocumentVersionRow)
                .where(ClinicDocumentVersionRow.document_id == accepted_document.id)
                .order_by(ClinicDocumentVersionRow.version_number)
            )
        )
        assert len(accepted_versions) == 2
        assert accepted_versions[0].content == extract_docx_text(originals["positive-accept"])
        assert Path(accepted_versions[0].docx_path).read_bytes() == originals["positive-accept"]
        assert hashlib.sha256(Path(accepted_versions[0].docx_path).read_bytes()).hexdigest() == (
            accepted_versions[0].docx_sha256
        )
        for document in (rejected_document, negative_document):
            versions = list(
                session.scalars(
                    select(ClinicDocumentVersionRow).where(
                        ClinicDocumentVersionRow.document_id == document.id
                    )
                )
            )
            assert len(versions) == 1
        persisted_publication = session.get(PublicationRow, publication_id)
        assert Path(persisted_publication.artifact_path).read_bytes() == source_bytes
        persisted_pdf = Path(persisted_publication.artifact_path).read_bytes()
        assert hashlib.sha256(persisted_pdf).hexdigest() == source_hash
    engine.dispose()


def _table_markup(docx: bytes) -> bytes:
    with ZipFile(BytesIO(docx)) as package:
        document_xml = package.read("word/document.xml")
    match = re.search(rb"<w:tbl(?:\s[^>]*)?>.*?</w:tbl>", document_xml, re.DOTALL)
    assert match is not None
    return match.group(0)


class _ApiResponse:
    def __init__(self, status_code: int, content: bytes):
        self.status_code = status_code
        self.content = content
        self.text = content.decode("utf-8", errors="replace")

    def json(self) -> dict | list:
        return json.loads(self.content)


class _LocalApiClient:
    def __init__(self, app, access_token: str):
        self.access_token = access_token
        self.port = _unused_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.port,
                log_level="critical",
                access_log=False,
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                self.get("/health")
                return self
            except OSError:
                time.sleep(0.05)
        raise AssertionError("ClinicOS HTTP server did not start")

    def __exit__(self, *_exc):
        self.server.should_exit = True
        self.thread.join(timeout=3)

    def get(self, path: str) -> _ApiResponse:
        return self._send(urlrequest.Request(f"{self.base_url}{path}"))

    def post(self, path: str, *, data=None, files=None, json_payload=None):
        if files:
            body, content_type = _multipart_body(data or {}, files)
        else:
            body = json.dumps(json_payload or {}).encode()
            content_type = "application/json"
        request = urlrequest.Request(
            f"{self.base_url}{path}",
            data=body,
            headers={"Content-Type": content_type},
            method="POST",
        )
        return self._send(request)

    def put(self, path: str, *, json_payload):
        request = urlrequest.Request(
            f"{self.base_url}{path}",
            data=json.dumps(json_payload).encode(),
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        return self._send(request)

    def _send(self, request) -> _ApiResponse:
        request.add_header("Authorization", f"Bearer {self.access_token}")
        try:
            with urlrequest.urlopen(request, timeout=10) as response:
                return _ApiResponse(response.status, response.read())
        except urlerror.HTTPError as error:
            return _ApiResponse(error.code, error.read())


def _unused_port() -> int:
    with socket.socket() as connection:
        connection.bind(("127.0.0.1", 0))
        return int(connection.getsockname()[1])


def _multipart_body(fields: dict, files: dict) -> tuple[bytes, str]:
    boundary = "----ClinicOSPositiveE2EBoundary"
    chunks = []
    for name, value in fields.items():
        chunks.extend(
            [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                str(value).encode("utf-8"),
                b"\r\n",
            ]
        )
    for name, (filename, content, content_type) in files.items():
        chunks.extend(
            [
                f"--{boundary}\r\n".encode(),
                (
                    f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                ).encode(),
                f"Content-Type: {content_type}\r\n\r\n".encode(),
                content,
                b"\r\n",
            ]
        )
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"
