from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from regulations.infrastructure import legal_import
from regulations.infrastructure.legal_import import (
    _decode_html,
    _decode_plain_text,
    _extract_docx_text,
    _extract_rtf_text,
    import_catalog,
    preview,
)
from regulations.infrastructure.models import (
    Base,
    LegalActRelationRow,
    LegalActRow,
    LegalActVersionRow,
    WatchlistRow,
)
from regulations.infrastructure.storage import FileArtifactStore


def test_import_is_idempotent_and_continues_after_source_error(monkeypatch) -> None:
    artifact_dir = Path("local_tests/legal_import_test_artifacts")
    artifact_dir.mkdir(parents=True, exist_ok=True)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    catalog = [
        {
            "id": "rf-2025-152",
            "official_title": "Federal act 152",
            "act_type": "Federal law",
            "number": "152-FZ",
            "adopted_on": "2025-01-01",
            "categories": ["personal_data"],
            "article_refs": ["10"],
            "legacy_alias_ids": ["old-article-reference"],
            "source_url": "https://minzdrav.gov.ru/152",
            "source_publication_id": "",
            "verification_status": "source_verified",
            "legal_status": "in_force",
            "monitor": True,
        },
        {
            "id": "rf-2023-736",
            "official_title": "Historical act 736",
            "act_type": "Government decree",
            "number": "736",
            "adopted_on": "2023-05-11",
            "categories": ["medical_general"],
            "source_url": None,
            "legal_status": "partially_in_force",
            "monitor": False,
        },
        {
            "id": "rf-2026-659",
            "official_title": "Replacement act 659",
            "act_type": "Government decree",
            "number": "659",
            "adopted_on": "2026-05-30",
            "categories": ["medical_general"],
            "source_url": "https://publication.pravo.gov.ru/document/0001202606010083",
            "source_publication_id": "0001202606010083",
            "effective_on": "2026-09-01",
            "legal_status": "in_force",
            "monitor": True,
            "relations": [
                {
                    "target_id": "rf-2023-736",
                    "relation_type": "partially_repeals",
                    "source_url": "https://publication.pravo.gov.ru/document/0001202606010083",
                }
            ],
        },
    ]

    fetches = 0

    def fake_fetch(url: str, publication_id: str) -> tuple[bytes, str, str]:
        nonlocal fetches
        if "0001202606010083" in url:
            raise OSError("temporary source error")
        fetches += 1
        body = f'<html><body data-request="{fetches}">Full law text</body></html>'
        return body.encode(), "text/html", url

    monkeypatch.setattr(legal_import, "_fetch_document", fake_fetch)
    store = FileArtifactStore(artifact_dir)
    with Session(engine) as session:
        session.add(
            LegalActRow(
                id=uuid4(),
                external_id="old-article-reference",
                title="Article reference card",
                categories=["personal_data"],
                article_refs=["10.1"],
                jurisdiction="federal",
                legal_status="unknown",
                verification_status="unverified",
            )
        )
        session.commit()
        first = import_catalog(session, catalog, store)
        second = import_catalog(session, catalog, store)
        assert first["acts_created"] == 3
        assert first["versions_created"] == 1
        assert first["relations_created"] == 1
        assert any("temporary source error" in row["reason"] for row in first["errors"])
        assert second["acts_created"] == 0
        assert second["versions_created"] == 0
        assert second["relations_created"] == 0
        assert session.scalar(select(func.count()).select_from(LegalActRow)) == 3
        assert session.scalar(select(func.count()).select_from(LegalActVersionRow)) == 1
        assert session.scalar(select(func.count()).select_from(LegalActRelationRow)) == 1
        assert session.scalar(select(func.count()).select_from(WatchlistRow)) == 2
        merged_card = session.scalar(
            select(LegalActRow).where(LegalActRow.external_id == "old-article-reference")
        )
        assert merged_card is not None
        assert merged_card.title == "Federal act 152"
        assert merged_card.article_refs == ["10", "10.1"]

    engine.dispose()


def test_preview_filters_and_rejects_ambiguous_number() -> None:
    catalog = [
        {"id": "federal-1", "number": "1", "categories": ["sanitary"]},
        {"id": "regional-1", "number": "1", "categories": ["regional"]},
    ]
    assert preview(catalog, category="regional") == [catalog[1]]
    try:
        preview(catalog, act_id="1")
    except ValueError as exc:
        assert "ambiguous" in str(exc)
    else:
        raise AssertionError("duplicate act numbers must require a stable catalog id")


def test_html_decoder_respects_official_windows_1251_charset() -> None:
    body = (
        '<meta charset="windows-1251"><p>Об информации</p>'.encode("cp1251")
    )
    assert _decode_html(body) == '<meta charset="windows-1251"><p>Об информации</p>'


def test_official_document_text_formats_are_extracted_without_ocr() -> None:
    docx = io.BytesIO()
    with ZipFile(docx, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Приказ № 785н</w:t></w:r></w:p></w:body></w:document>",
        )
    assert _extract_docx_text(docx.getvalue()) == "Приказ № 785н"

    rtf = r"{\rtf1\ansi\ansicpg1251 Приказ \'b9 785\'ed\par Действует}"
    assert "Приказ № 785н\nДействует" == _extract_rtf_text(rtf.encode("cp1251"))
    assert _decode_plain_text("Текст акта".encode("cp1251")) == "Текст акта"


def test_import_retries_text_extraction_for_existing_incomplete_original(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    catalog = [
        {
            "id": "rf-2024-77",
            "official_title": "Act 77",
            "number": "77",
            "adopted_on": "2024-01-01",
            "categories": [],
            "source_url": "https://minzdrav.gov.ru/act-77",
            "legal_status": "in_force",
        }
    ]
    monkeypatch.setattr(
        legal_import,
        "_fetch_document",
        lambda url, publication_id: (b"%PDF-original", "application/pdf", url),
    )
    monkeypatch.setattr(
        legal_import,
        "extract_pdf_text",
        lambda path: SimpleNamespace(status="ocr_unavailable", text=""),
    )
    store = FileArtifactStore(tmp_path / "artifacts")
    with Session(engine) as session:
        first = import_catalog(session, catalog, store)
        monkeypatch.setattr(
            legal_import,
            "extract_pdf_text",
            lambda path: SimpleNamespace(status="ocr_completed", text="Full legal text"),
        )
        second = import_catalog(session, catalog, store)
        version = session.scalar(select(LegalActVersionRow))
        assert first["versions_created"] == 1
        assert second["versions_created"] == 0
        assert version is not None
        assert version.text_content == "Full legal text"
        assert version.completeness_status == "full"
        assert session.scalar(select(func.count()).select_from(LegalActVersionRow)) == 1
    engine.dispose()
