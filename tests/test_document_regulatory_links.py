from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select

from regulations.clinic_workflow import (
    analyze_document_regulatory_links,
    import_clinic_document,
)
from regulations.infrastructure.docx_files import build_demo_docx
from regulations.infrastructure.models import (
    ClinicDocumentRegulatoryLinkRow,
    ClinicDocumentRow,
    ClinicDocumentVersionRow,
    LegalActRow,
    LegalActVersionRow,
    OrganizationRow,
)


def _act(
    session,
    *,
    title: str,
    number: str,
    categories: list[str] | None = None,
) -> LegalActRow:
    row = LegalActRow(
        id=uuid4(),
        external_id=f"test-{uuid4().hex}",
        title=title,
        act_type="Федеральный закон",
        number=number,
        categories=categories or [],
        legal_status="in_force",
    )
    session.add(row)
    session.flush()
    return row


def test_import_links_explicit_citation_and_article_without_watchlist(runtime):
    session, _, store = runtime
    organization = OrganizationRow(
        id=uuid4(), name="Synthetic Clinic", created_at=datetime.now(UTC)
    )
    session.add(organization)
    act = _act(
        session,
        title="Федеральный закон от 27.07.2006 № 152-ФЗ о персональных данных",
        number="152-ФЗ",
        categories=["personal_data"],
    )
    content = (
        "Политика обработки персональных данных. В соответствии с Федеральным законом "
        "от 27.07.2006 № 152-ФЗ, статья 18, организация обрабатывает персональные данные."
    )
    doc = import_clinic_document(
        session,
        title="Политика ПДн",
        organization_id=organization.id,
        docx_bytes=build_demo_docx("Политика ПДн", content),
        artifact_store=store,
        link_analyzer=lambda *_: (_ for _ in ()).throw(
            AssertionError("LLM called for direct reference")
        ),
    )
    session.flush()

    links = list(
        session.scalars(
            select(ClinicDocumentRegulatoryLinkRow).where(
                ClinicDocumentRegulatoryLinkRow.document_id == doc.id
            )
        )
    )
    assert len(links) == 1
    link = links[0]
    assert link.act_id == act.id
    assert link.status == "explicit_reference"
    assert "статья 18" in link.article_refs
    assert act.external_id in doc.regulatory_act_external_ids
    assert session.scalar(select(ClinicDocumentRow).where(ClinicDocumentRow.id == doc.id))


def test_ambiguous_number_is_saved_as_unresolved(runtime):
    session, _, store = runtime
    organization = OrganizationRow(
        id=uuid4(), name="Synthetic Clinic", created_at=datetime.now(UTC)
    )
    session.add(organization)
    _act(session, title="Федеральный закон № 12-ФЗ о медицине", number="12-ФЗ")
    _act(session, title="Федеральный закон № 12-ФЗ о рекламе", number="12-ФЗ")
    doc = import_clinic_document(
        session,
        title="Внутренняя памятка",
        organization_id=organization.id,
        docx_bytes=build_demo_docx("Памятка", "См. документ № 12."),
        artifact_store=store,
        link_analyzer=lambda *_: {"associations": []},
    )
    link = session.scalar(
        select(ClinicDocumentRegulatoryLinkRow).where(
            ClinicDocumentRegulatoryLinkRow.document_id == doc.id
        )
    )
    assert link is not None
    assert link.act_id is None
    assert link.status == "unresolved"
    assert link.uncertainty


def test_generic_law_topic_is_not_an_explicit_act_title_reference(runtime):
    session, _, store = runtime
    organization = OrganizationRow(
        id=uuid4(), name="Synthetic Clinic", created_at=datetime.now(UTC)
    )
    session.add(organization)
    act = _act(
        session,
        title="Федеральный закон «О персональных данных»",
        number="152-ФЗ",
        categories=["personal_data"],
    )
    doc = import_clinic_document(
        session,
        title="Согласие на обработку данных",
        organization_id=organization.id,
        docx_bytes=build_demo_docx(
            "Согласие",
            "Согласие обрабатывается в соответствии с законодательством РФ о персональных данных.",
        ),
        artifact_store=store,
    )
    links = list(
        session.scalars(
            select(ClinicDocumentRegulatoryLinkRow).where(
                ClinicDocumentRegulatoryLinkRow.document_id == doc.id,
                ClinicDocumentRegulatoryLinkRow.act_id == act.id,
            )
        )
    )
    assert len(links) == 1
    assert links[0].status == "needs_review"
    assert links[0].method == "rules"
    assert act.external_id not in doc.regulatory_act_external_ids
    quoted_doc = import_clinic_document(
        session,
        title="Положение с прямым названием акта",
        organization_id=organization.id,
        docx_bytes=build_demo_docx(
            "Положение",
            "Оператор руководствуется Федеральным законом «О персональных данных».",
        ),
        artifact_store=store,
    )
    quoted_link = session.scalar(
        select(ClinicDocumentRegulatoryLinkRow).where(
            ClinicDocumentRegulatoryLinkRow.document_id == quoted_doc.id,
            ClinicDocumentRegulatoryLinkRow.act_id == act.id,
        )
    )
    assert quoted_link is not None
    assert quoted_link.status == "explicit_reference"
    assert act.external_id in quoted_doc.regulatory_act_external_ids
    quoted_doc = import_clinic_document(
        session,
        title="Положение с прямым названием акта",
        organization_id=organization.id,
        docx_bytes=build_demo_docx(
            "Положение",
            "Оператор руководствуется Федеральным законом «О персональных данных».",
        ),
        artifact_store=store,
    )
    quoted_link = session.scalar(
        select(ClinicDocumentRegulatoryLinkRow).where(
            ClinicDocumentRegulatoryLinkRow.document_id == quoted_doc.id,
            ClinicDocumentRegulatoryLinkRow.act_id == act.id,
        )
    )
    assert quoted_link is not None
    assert quoted_link.status == "explicit_reference"
    assert act.external_id in quoted_doc.regulatory_act_external_ids


def test_inferred_link_requires_review_and_is_deduplicated(runtime):
    session, _, store = runtime
    organization = OrganizationRow(
        id=uuid4(), name="Synthetic Clinic", created_at=datetime.now(UTC)
    )
    session.add(organization)
    act = _act(
        session,
        title="Федеральный закон о персональных данных",
        number="152-ФЗ",
        categories=["personal_data"],
    )
    content = "Политика обработки персональных данных оператором медицинской организации."

    def analyzer(_system, payload):
        return {
            "associations": [
                {
                    "act_external_id": act.external_id,
                    "source_excerpt": "оператором медицинской организации",
                    "legal_basis_quote": "не подтвержденная цитата",
                    "rationale": "Содержание касается обработки данных.",
                }
            ]
        }

    doc = import_clinic_document(
        session,
        title="Политика ПДн",
        organization_id=organization.id,
        docx_bytes=build_demo_docx("Политика ПДн", content),
        artifact_store=store,
    )
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == doc.id)
    )
    assert version is not None
    assert version.regulatory_analysis_status == "awaiting_review"
    analyze_document_regulatory_links(session, doc, version, analyzer=analyzer)
    assert version.regulatory_analysis_status == "completed"
    before = len(
        list(
            session.scalars(
                select(ClinicDocumentRegulatoryLinkRow).where(
                    ClinicDocumentRegulatoryLinkRow.document_version_id == version.id
                )
            )
        )
    )
    analyze_document_regulatory_links(session, doc, version, analyzer=analyzer)
    rows = list(
        session.scalars(
            select(ClinicDocumentRegulatoryLinkRow).where(
                ClinicDocumentRegulatoryLinkRow.document_version_id == version.id
            )
        )
    )
    assert len(rows) == before == 1
    assert rows[0].status == "needs_review"
    assert rows[0].legal_basis is None
    assert act.external_id not in doc.regulatory_act_external_ids


def test_inferred_link_promotes_only_with_exact_verified_basis(runtime):
    session, _, store = runtime
    organization = OrganizationRow(
        id=uuid4(), name="Synthetic Clinic", created_at=datetime.now(UTC)
    )
    session.add(organization)
    act = _act(
        session,
        title="Федеральный закон о персональных данных",
        number="152-ФЗ",
        categories=["personal_data"],
    )
    basis = "Оператор обязан обеспечивать конфиденциальность персональных данных."
    act_version = LegalActVersionRow(
        id=uuid4(),
        act_id=act.id,
        text_content=basis,
        source_url="https://example.test/synthetic-full-act",
        content_sha256="b" * 64,
        retrieved_at=datetime.now(UTC),
        verification_status="confirmed_current",
        completeness_status="full",
        version_kind="consolidated_text",
    )
    session.add(act_version)
    content = "Политика обработки персональных данных оператором медицинской организации."
    doc = import_clinic_document(
        session,
        title="Политика ПДн",
        organization_id=organization.id,
        docx_bytes=build_demo_docx("Политика ПДн", content),
        artifact_store=store,
    )
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == doc.id)
    )
    assert version is not None

    def analyzer(_system, _payload):
        return {
            "associations": [
                {
                    "act_external_id": act.external_id,
                    "source_excerpt": "оператором медицинской организации",
                    "legal_basis_quote": basis,
                    "rationale": "Содержание относится к обязанности оператора.",
                }
            ]
        }

    analyze_document_regulatory_links(session, doc, version, analyzer=analyzer)
    link = session.scalar(
        select(ClinicDocumentRegulatoryLinkRow).where(
            ClinicDocumentRegulatoryLinkRow.document_version_id == version.id
        )
    )
    assert link is not None
    assert link.status == "inferred_applicable"
    assert link.legal_act_version_id == act_version.id
    assert link.legal_basis == basis
    assert act.external_id in doc.regulatory_act_external_ids


def test_external_permit_skips_inference(runtime):
    session, _, store = runtime
    organization = OrganizationRow(
        id=uuid4(), name="Synthetic Clinic", created_at=datetime.now(UTC)
    )
    session.add(organization)
    _act(session, title="Федеральный закон № 152-ФЗ о данных", number="152-ФЗ")
    doc = import_clinic_document(
        session,
        title="Медицинская лицензия",
        organization_id=organization.id,
        docx_bytes=build_demo_docx("Лицензия", "Л041-00000-00/00000000"),
        artifact_store=store,
        document_kind="external_permit",
        source_url="https://example.test/license",
        link_analyzer=lambda *_: (_ for _ in ()).throw(AssertionError("permit sent to LLM")),
    )
    version = session.scalar(
        select(ClinicDocumentVersionRow).where(ClinicDocumentVersionRow.document_id == doc.id)
    )
    assert version is not None
    assert version.regulatory_analysis_status == "completed_rules_only"


def test_estiline_public_documents_import_from_prepared_docx(runtime):
    session, _, store = runtime
    fixture_dir = Path(__file__).parents[1] / "local_tests" / "fixtures" / "estiline"
    manifest = json.loads((fixture_dir / "manifest.json").read_text(encoding="utf-8"))
    organization = OrganizationRow(
        id=uuid4(), name="Synthetic EstiLine", created_at=datetime.now(UTC)
    )
    session.add(organization)
    imported = []

    for spec in manifest["prepared_documents"]:
        imported.append(
            import_clinic_document(
                session,
                title=spec["title"],
                organization_id=organization.id,
                docx_bytes=(fixture_dir / spec["docx_file"]).read_bytes(),
                artifact_store=store,
                document_kind=(
                    "external_permit" if spec["key"] == "medical_license" else "internal"
                ),
                source_url=spec["source_url"],
            )
        )

    assert len(imported) == 5
    assert {document.document_kind for document in imported} == {"internal", "external_permit"}
    assert all(document.source_url for document in imported)
    versions = list(
        session.scalars(
            select(ClinicDocumentVersionRow).where(
                ClinicDocumentVersionRow.document_id.in_([document.id for document in imported])
            )
        )
    )
    assert len(versions) == 5
    assert all(version.docx_path and version.docx_sha256 for version in versions)
    versions_by_document = {version.document_id: version for version in versions}
    for spec, document in zip(manifest["prepared_documents"], imported, strict=True):
        version = versions_by_document[document.id]
        docx_bytes = (fixture_dir / spec["docx_file"]).read_bytes()
        assert version.docx_sha256 == spec["docx_sha256"]
        assert hashlib.sha256(docx_bytes).hexdigest() == spec["docx_sha256"]
        if spec.get("docx_text_matches_extracted"):
            expected_text = (fixture_dir / spec["extracted_text_file"]).read_text(encoding="utf-8")
            assert version.content.strip() == expected_text.strip()
    license_doc = next(doc for doc in imported if doc.document_kind == "external_permit")
    license_version = next(version for version in versions if version.document_id == license_doc.id)
    assert license_version.regulatory_analysis_status == "completed_rules_only"
    assert all(
        version.regulatory_analysis_status in {"completed_rules_only", "awaiting_review"}
        for version in versions
        if version.document_id != license_doc.id
    )
