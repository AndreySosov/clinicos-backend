from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.app import create_app
from api.authentication import Principal
from api.routes import legal_acts
from api.routes.legal_acts import (
    download_legal_act_original,
    get_legal_act,
    get_legal_act_version_text,
    get_legal_catalog_summary,
    list_legal_act_documents,
    list_legal_act_versions,
    list_legal_acts,
)
from regulations.infrastructure.models import (
    Base,
    ClinicDocumentRegulatoryLinkRow,
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    LegalActRelationRow,
    LegalActRow,
    LegalActVersionRow,
    OrganizationRow,
    PublicationRow,
)


@pytest.fixture
def catalog_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _organization(session, name: str) -> OrganizationRow:
    organization = OrganizationRow(id=uuid4(), name=name, created_at=datetime.now(UTC))
    session.add(organization)
    session.flush()
    return organization


def _principal(organization: OrganizationRow) -> Principal:
    return Principal(
        user_id=uuid4(),
        organization_id=organization.id,
        email=f"owner-{organization.id}@example.test",
        session_id=uuid4(),
    )


def _act(session) -> LegalActRow:
    act = LegalActRow(
        id=uuid4(),
        external_id="act-fixture-152",
        title="Федеральный закон о тестовых данных",
        act_type="federal_law",
        number="152-ФЗ",
        adopted_on=date(2006, 7, 27),
        issuing_authority="Государственная Дума",
        jurisdiction="federal",
        categories=["personal_data"],
        article_refs=["статья 5"],
        official_source_url="https://example.test/act",
        legal_status="in_force",
        verification_status="official_source_currentness_unconfirmed",
        last_checked_at=datetime.now(UTC),
    )
    session.add(act)
    session.flush()
    return act


def _act_version(session, act: LegalActRow, original_path: str | None = None):
    version = LegalActVersionRow(
        id=uuid4(),
        act_id=act.id,
        valid_from=date(2025, 1, 1),
        valid_through=None,
        text_content="Текст нормы о безопасной обработке тестовых сведений.",
        original_path=original_path,
        source_url="https://example.test/act.pdf",
        content_sha256="a" * 64,
        retrieved_at=datetime.now(UTC),
        verification_status="official_source_currentness_unconfirmed",
        completeness_status="full",
        version_kind="initial_publication",
    )
    session.add(version)
    session.flush()
    return version


def _linked_document(session, organization: OrganizationRow, act: LegalActRow, suffix: str):
    document = ClinicDocumentRow(
        id=uuid4(),
        organization_id=organization.id,
        external_key=f"legal-base-{suffix}",
        title=f"Политика клиники {suffix}",
        document_kind="internal",
        source_url=None,
        topic_tags=[],
        regulatory_act_external_ids=[act.external_id],
        created_at=datetime.now(UTC),
        archived_at=None,
    )
    session.add(document)
    session.flush()
    version = ClinicDocumentVersionRow(
        id=uuid4(),
        document_id=document.id,
        version_number=1,
        content="Ссылка на законодательство.",
        content_sha256=suffix[:1].lower() * 64,
        docx_path=None,
        docx_sha256=None,
        regulatory_analysis_status="completed_rules_only",
        regulatory_analysis_error=None,
        regulatory_analysis_result=None,
        created_at=datetime.now(UTC),
        change_reason=None,
    )
    session.add(version)
    session.flush()
    link = ClinicDocumentRegulatoryLinkRow(
        id=uuid4(),
        organization_id=organization.id,
        document_id=document.id,
        document_version_id=version.id,
        act_id=act.id,
        legal_act_version_id=None,
        status="potentially_applicable",
        method="rules",
        reference_text="152-ФЗ",
        article_refs=["статья 5"],
        document_excerpt="Ссылка на законодательство.",
        legal_basis="Нормативная ссылка в документе.",
        explanation="Проверочная связь.",
        uncertainty=None,
        dedupe_key=suffix[:1].lower() * 64,
        created_at=datetime.now(UTC),
    )
    session.add(link)
    session.flush()
    return document, version


def _catalog_selected_document(session, organization: OrganizationRow, act: LegalActRow):
    document = ClinicDocumentRow(
        id=uuid4(),
        organization_id=organization.id,
        external_key="catalog-selected-document",
        title="Документ с каталогной привязкой",
        document_kind="internal",
        source_url=None,
        topic_tags=[],
        regulatory_act_external_ids=[act.external_id],
        created_at=datetime.now(UTC),
        archived_at=None,
    )
    session.add(document)
    session.flush()
    return document


def test_catalog_search_filters_and_summary_use_saved_data(catalog_session):
    session = catalog_session
    organization = _organization(session, "Каталог клиника")
    act = _act(session)
    _act_version(session, act)
    _linked_document(session, organization, act, "one")
    _linked_document(session, _organization(session, "Другая клиника"), act, "two")
    _catalog_selected_document(session, organization, act)

    principal = _principal(organization)
    result = list_legal_acts(
        session,
        principal,
        limit=10,
        offset=0,
        q="безопасной обработке",
        category="personal_data",
        act_type=None,
        legal_status="in_force",
        has_full_text=True,
        currentness="needs_review",
        linked_to_clinic=True,
    )

    assert result["total"] == 1
    assert result["items"][0]["id"] == str(act.id)
    assert result["items"][0]["has_full_text"] is True
    assert result["items"][0]["currentness_status"] == "needs_review"
    assert result["items"][0]["related_documents_count"] == 2

    summary = get_legal_catalog_summary(session)
    assert summary["total_acts"] == 1
    assert summary["acts_with_full_text"] == 1
    assert summary["acts_with_confirmed_currentness"] == 0
    assert summary["acts_missing_text_or_needing_review"] == 1


def test_act_card_versions_and_documents_are_scoped_to_principal(catalog_session):
    session = catalog_session
    organization = _organization(session, "Первая клиника")
    other_organization = _organization(session, "Вторая клиника")
    act = _act(session)
    version = _act_version(session, act)
    _linked_document(session, organization, act, "one")
    _linked_document(session, other_organization, act, "two")
    _catalog_selected_document(session, organization, act)

    detail = get_legal_act(act.id, session, _principal(organization))
    versions = list_legal_act_versions(act.id, session)
    text = get_legal_act_version_text(act.id, version.id, session)
    documents = list_legal_act_documents(act.id, session, _principal(organization))

    assert detail["monitoring"]["linked_to_clinic"] is True
    assert detail["currentness_status"] == "needs_review"
    assert versions[0]["is_currentness_confirmed"] is False
    assert text["text"].startswith("Текст нормы")
    assert len(documents) == 2
    assert {item["link"]["method"] for item in documents} == {
        "rules",
        "catalog_selection",
    }


def test_original_download_is_limited_to_artifact_storage(catalog_session, monkeypatch):
    session = catalog_session
    act = _act(session)
    test_data_dir = Path(__file__).resolve().parents[1] / "local_tests"
    artifact_root = test_data_dir / "artifacts"
    stored = artifact_root / "sha256" / "aa" / f"{uuid4().hex}{'a' * 32}"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(b"fixture original")
    version = _act_version(session, act, str(stored))
    monkeypatch.setattr(
        legal_acts,
        "get_settings",
        lambda: SimpleNamespace(data_dir=test_data_dir),
    )

    outside = test_data_dir / f"outside-{uuid4().hex}.pdf"
    outside.write_bytes(b"not an artifact")
    try:
        response = download_legal_act_original(act.id, version.id, session)
        assert Path(response.path) == stored
        assert response.filename.endswith(".pdf")

        version.original_path = str(outside)
        session.flush()
        with pytest.raises(LookupError, match="недоступен"):
            download_legal_act_original(act.id, version.id, session)
    finally:
        stored.unlink(missing_ok=True)
        outside.unlink(missing_ok=True)


def test_relations_publications_and_openapi_are_available(catalog_session):
    session = catalog_session
    organization = _organization(session, "Клиника с историей изменений")
    other_organization = _organization(session, "Изолированная клиника")
    act = _act(session)
    other_act = LegalActRow(
        id=uuid4(),
        external_id="act-fixture-amendment",
        title="Изменяющий акт для теста",
        categories=[],
        article_refs=[],
        legal_status="in_force",
        verification_status="unverified",
    )
    session.add(other_act)
    session.flush()
    session.add(
        LegalActRelationRow(
            id=uuid4(),
            source_act_id=other_act.id,
            target_act_id=act.id,
            relation_type="amends",
            source_url="https://example.test/relation",
            verified_at=datetime.now(UTC),
        )
    )
    own_document, _ = _linked_document(session, organization, act, "one")
    other_document, _ = _linked_document(session, other_organization, act, "two")
    session.add(
        PublicationRow(
            id=uuid4(),
            source_name="legal_api_fixture",
            external_id="publication-fixture-1",
            dedup_key="id:publication-fixture-1",
            kind="amendment",
            link_state="linked",
            affected_act_id=act.id,
            source_url="https://example.test/publication",
            published_on=datetime.now(UTC),
            effective_on=None,
            artifact_sha256="b" * 64,
            artifact_path="/tmp/publication-fixture-1.pdf",
            detected_at=datetime.now(UTC),
            processing_state="completed",
            source_metadata={
                "official_title": "Публикация об изменении тестового акта",
                "document_impacts": [
                    {
                        "document_id": str(own_document.id),
                        "document_external_key": own_document.external_key,
                        "change_status": "potentially_affected",
                    },
                    {
                        "document_id": str(other_document.id),
                        "document_external_key": other_document.external_key,
                        "change_status": "requires_change",
                    },
                ],
            },
        )
    )
    session.flush()

    relations = legal_acts.list_legal_act_relations(act.id, session)
    publications = legal_acts.list_legal_act_publications(act.id, session, _principal(organization))
    openapi = create_app(session.get_bind()).openapi()["paths"]

    assert relations[0]["related_act"]["id"] == str(other_act.id)
    assert len(publications) == 1
    assert [impact["document_external_key"] for impact in publications[0]["document_impacts"]] == [
        own_document.external_key
    ]
    assert "/api/legal-acts/summary" in openapi
    assert openapi["/api/legal-acts"]["get"]["security"]
    assert "/api/legal-acts/{act_id}/versions/{version_id}/original" in openapi
