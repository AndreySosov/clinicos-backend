from __future__ import annotations

import hashlib
import os
from datetime import date
from pathlib import Path

import pytest
from dotenv import load_dotenv
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from clinicos.regulations.application import check_source, create_watch
from clinicos.regulations.domain import CheckStatus
from clinicos.regulations.infrastructure.document_processing import process_candidate_document
from clinicos.regulations.infrastructure.models import Base, PublicationRow
from clinicos.regulations.infrastructure.repositories import SqlRegulationsRepository
from clinicos.regulations.infrastructure.source_pravo import PravoPublicationSource
from clinicos.regulations.infrastructure.storage import FileArtifactStore

load_dotenv()
pytestmark = pytest.mark.integration
LIVE_ENABLED = os.environ.get("CLINICOS_RUN_LIVE_SOURCE") == "1"
LLM_CONFIGURED = bool(
    (os.environ.get("ROUTERAI_API_KEY") or os.environ.get("LLM_API_KEY"))
    and (os.environ.get("ROUTERAI_MODEL") or os.environ.get("LLM_MODEL"))
)
CASE_DATE = date(2026, 6, 1)
CASE_659_ID = "0001202606010083"
CASE_736_ID = "0001202305120025"


@pytest.mark.skipif(
    not LIVE_ENABLED, reason="set CLINICOS_RUN_LIVE_SOURCE=1 for official source checks"
)
def test_live_historical_archive_finds_659_against_watched_736_and_deduplicates(
    tmp_path: Path,
):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    artifact_store = FileArtifactStore(tmp_path / "artifacts")
    act_title = (
        "Постановление Правительства Российской Федерации от 11.05.2023 № 736 "
        "Об утверждении Правил предоставления медицинскими организациями "
        "платных медицинских услуг и признании утратившими силу некоторых актов"
    )
    try:
        with Session(engine) as session:
            repository = SqlRegulationsRepository(session)
            repository.add_act(CASE_736_ID, act_title)
            stored_act = repository.find_act_by_external_id(CASE_736_ID)
            create_watch(repository, stored_act.id)
            source = PravoPublicationSource()

            first = check_source(
                repository,
                source,
                artifact_store,
                from_date=CASE_DATE,
                through_date=CASE_DATE,
                candidate_processor=process_candidate_document,
            )
            session.commit()
            publication = session.scalar(
                select(PublicationRow).where(PublicationRow.external_id == CASE_659_ID)
            )
            assert first.status == CheckStatus.PUBLICATIONS_FOUND
            assert first.coverage_state == "source_reported_complete"
            assert first.coverage_through == CASE_DATE
            assert publication is not None
            assert publication.external_id != CASE_736_ID
            assert publication.link_state == "needs_review"
            assert publication.source_metadata["candidate_act_external_ids"] == [CASE_736_ID]
            assert publication.source_metadata["text_extraction"]["status"] in {
                "text_layer",
                "ocr_completed",
            }
            assert any(
                mention["act_external_id"] == CASE_736_ID
                for mention in publication.source_metadata["detected_act_mentions"]
            )
            if LLM_CONFIGURED:
                assert publication.source_metadata["analysis_status"] == "completed"
                analysis = publication.source_metadata["change_analysis"]
                assert analysis["affected_act_external_id"] == CASE_736_ID
                assert analysis["status"] == "needs_review"
                assert analysis["publication_url"] == publication.source_url
                assert analysis["affected_act_url"].endswith(CASE_736_ID)
                assert analysis["source_quotes"]
            else:
                assert publication.source_metadata["analysis_status"] == "failed"
                assert (
                    "LLM_API_KEY"
                    in publication.source_metadata["analysis_error"]["message"]
                )
            original = Path(publication.artifact_path).read_bytes()
            assert original.startswith(b"%PDF-")
            assert publication.artifact_sha256 == hashlib.sha256(original).hexdigest()

            second = check_source(
                repository,
                source,
                artifact_store,
                from_date=CASE_DATE,
                through_date=CASE_DATE,
                candidate_processor=process_candidate_document,
            )
            session.commit()
            assert second.status == CheckStatus.CHECKED_NO_CHANGES
            assert len(list(session.scalars(select(PublicationRow)))) == 1
    finally:
        engine.dispose()
