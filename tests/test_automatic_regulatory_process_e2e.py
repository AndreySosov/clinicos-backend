from __future__ import annotations

import os
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import UploadFile
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import cli
from api.authentication import Principal
from api.routes.documents import create_document
from api.routes.publications import publication_proposals
from regulations import clinic_workflow
from regulations.domain import PublicationKind, SourceBatch, SourcePublication
from regulations.infrastructure import document_processing
from regulations.infrastructure.models import (
    Base,
    ClinicDocumentRegulatoryLinkRow,
    DocumentChangeProposalRow,
    LegalActRow,
    OrganizationRow,
    PublicationRow,
    WatchlistRow,
)
from regulations.infrastructure.storage import FileArtifactStore

ROOT = Path(__file__).parents[1]
ACT_ID = "0001202305120025"
PUBLICATION_ID = "0001202606010083"
PUBLICATION_URL = f"https://publication.pravo.gov.ru/Document/View/{PUBLICATION_ID}"


def test_upload_and_scheduled_check_prepare_proposal_without_manual_steps(
    tmp_path, monkeypatch
):
    cli.load_environment()
    tessdata_dir = os.environ.get("CLINICOS_TESSDATA_DIR")
    if tessdata_dir and not Path(tessdata_dir).is_absolute():
        monkeypatch.setenv(
            "CLINICOS_TESSDATA_DIR",
            str(ROOT / tessdata_dir),
        )
    engine = create_engine(f"sqlite:///{tmp_path / 'automatic-process.sqlite3'}")
    Base.metadata.create_all(engine)
    store = FileArtifactStore(tmp_path / "artifacts")
    organization_id = uuid4()
    act_title = (
        "Постановление Правительства Российской Федерации от 11.05.2023 № 736 "
        "Об утверждении Правил предоставления медицинскими организациями "
        "платных медицинских услуг и признании утратившими силу некоторых актов"
    )
    with Session(engine) as session:
        session.add(
            OrganizationRow(
                id=organization_id,
                name="ClinicOS automatic process fixture",
                created_at=datetime.now(UTC),
            )
        )
        session.add(
            LegalActRow(
                id=uuid4(),
                external_id=ACT_ID,
                title=act_title,
                act_type="Постановление Правительства Российской Федерации",
                number="736",
                adopted_on=datetime(2023, 5, 11).date(),
                issuing_authority="Правительство Российской Федерации",
                categories=["medical_general"],
                legal_status="in_force",
            )
        )
        session.commit()

    principal = Principal(
        user_id=uuid4(),
        organization_id=organization_id,
        email="reviewer@example.test",
        session_id=uuid4(),
    )
    def deterministic_publication_analysis(_system, payload, **kwargs):
        del kwargs
        mention = next(
            item
            for item in payload["detected_number_mentions"]
            if item["act_external_id"] == ACT_ID
        )
        quote = mention["quote"]
        return {
            "classification": "change_detected",
            "affected_act_external_id": ACT_ID,
            "affected_act_title": act_title,
            "change_nature": "repeal",
            "summary": "Постановление № 659 отменяет прежние Правила № 736.",
            "change_basis": "В тексте прямо указано признание прежних Правил утратившими силу.",
            "source_quotes": [{"quote": quote, "page": mention["page"]}],
            "source_facts": [
                {
                    "kind": "repealed_provision",
                    "fact": "Прежние Правила № 736 признаны утратившими силу.",
                    "quote": quote,
                    "page": mention["page"],
                }
            ],
            "status": "needs_review",
        }

    proposal_model_calls = 0

    def deterministic_impact_and_proposal(_system, payload):
        nonlocal proposal_model_calls
        if "required_result" in payload:
            facts = payload["verified_source_facts"]
            fact = facts[0]
            document = payload["document"]
            excerpt = next(
                paragraph for paragraph in document["text"].split("\n\n") if "736" in paragraph
            )
            return {
                "impact_status": "affected",
                "affected_act_external_id": ACT_ID,
                "publication_external_id": payload["publication"]["id"],
                "document_version_id": document["version_id"],
                "change_basis_type": "explicit_repealed_reference",
                "changed_provision": fact["quote"],
                "source_fact_indexes": [fact["index"]],
                "document_excerpt": excerpt,
                "explanation": "Внутренний документ прямо ссылается на отменённые Правила № 736.",
                "uncertainty_reason": "",
            }

        proposal_model_calls += 1
        text = payload["document_text"]
        before = next(paragraph for paragraph in text.split("\n\n") if "736" in paragraph)
        after = before.replace("11.05.2023 № 736", "30.05.2026 № 659")
        return {
            "change_status": "requires_change",
            "change_basis_type": "explicit_repealed_reference",
            "impact_summary": "Документ прямо упоминает отменённые Правила № 736.",
            "needs_review": True,
            "before_text": before,
            "proposed_text": after,
            "rationale": "Публикация № 659 признала Правила № 736 утратившими силу.",
            "source_quote_indexes": [0],
            "source_fact_indexes": [0],
        }

    class Local659Source:
        name = "pravo_archive"

        def fetch_publications(self, *args, **kwargs):
            del args, kwargs
            return SourceBatch(
                publications=(
                    SourcePublication(
                        source_name=self.name,
                        external_id=PUBLICATION_ID,
                        kind=PublicationKind.AMENDMENT,
                        source_url=PUBLICATION_URL,
                        related_act_external_ids=(),
                        source_metadata={
                            "official_title": (
                                "Постановление Правительства Российской Федерации "
                                "от 30.05.2026 № 659"
                            ),
                            "triage_status": "candidate",
                            "document_fetched": True,
                        },
                        payload=(
                            ROOT
                            / "tests"
                            / "fixtures"
                            / "legal_source"
                            / f"{PUBLICATION_ID}.pdf"
                        ).read_bytes(),
                    ),
                )
            )

    monkeypatch.setattr(
        document_processing,
        "openai_compatible_json",
        deterministic_publication_analysis,
    )
    monkeypatch.setattr(
        clinic_workflow,
        "openai_compatible_json",
        deterministic_impact_and_proposal,
    )
    monkeypatch.setattr(cli, "_engine", lambda: engine)
    monkeypatch.setattr(cli, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "PravoPublicationSource", Local659Source)

    try:
        original_docx = (
            ROOT / "tests" / "fixtures" / "docx" / "clinic_policy_direct_736_accept.docx"
        ).read_bytes()
        with Session(engine) as session:
            document_json = create_document(
                title="Политика с прямой ссылкой на Правила № 736",
                document=UploadFile(filename="policy.docx", file=BytesIO(original_docx)),
                session=session,
                artifact_store=store,
                principal=principal,
            )
        document_id = document_json["id"]
        document_uuid = UUID(document_id)
        assert document_json["regulatory_act_external_ids"] == [ACT_ID]

        with Session(engine) as session:
            links = list(
                session.scalars(
                    select(ClinicDocumentRegulatoryLinkRow).where(
                        ClinicDocumentRegulatoryLinkRow.document_id == document_uuid
                    )
                )
            )
            assert len(links) == 1
            assert links[0].status == "explicit_reference"
            assert not list(session.scalars(select(WatchlistRow)))

        # This argv is the action registered by scripts/register-regulations-task.ps1.
        assert cli.main(["regulations", "check", "--source", "pravo"]) == 0

        with Session(engine) as session:
            publication = session.scalar(
                select(PublicationRow).where(PublicationRow.external_id == PUBLICATION_ID)
            )
            assert publication is not None
            assert publication.source_metadata["analysis_status"] == "completed"
            assert (
                publication.source_metadata["change_analysis"]["affected_act_external_id"]
                == ACT_ID
            )
            assert (
                publication.source_metadata["document_impacts"][0]["impact_status"]
                == "affected"
            )
            proposals = list(
                session.scalars(
                    select(DocumentChangeProposalRow).where(
                        DocumentChangeProposalRow.publication_id == publication.id
                    )
                )
            )
            assert len(proposals) == 1
            assert proposals[0].status == "pending"
            assert Path(proposals[0].prepared_docx_path).is_file()
            assert "736" in proposals[0].before_text
            assert "659" in proposals[0].proposed_text
            publication_id = publication.id

        with Session(engine) as session:
            api_proposals = publication_proposals(publication_id, session, principal)
            assert len(api_proposals) == 1
            assert api_proposals[0]["status"] == "pending"

        assert cli.main(["regulations", "check", "--source", "pravo"]) == 0
        with Session(engine) as session:
            assert len(list(session.scalars(select(PublicationRow)))) == 1
            assert len(list(session.scalars(select(DocumentChangeProposalRow)))) == 1
        assert proposal_model_calls == 1
    finally:
        engine.dispose()
