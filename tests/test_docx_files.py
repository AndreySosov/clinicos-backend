from __future__ import annotations

from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from clinicos.regulations.infrastructure.docx_files import (
    WORD_NS,
    DocxError,
    build_demo_docx,
    extract_docx_text,
    replace_docx_fragment,
)


def test_fragment_replacement_preserves_other_text_formatting_and_table():
    source = build_demo_docx(
        "Synthetic policy",
        "Unaffected paragraph.\n\nKeep this paragraph.\n\nA target paragraph for review.",
    )
    before = b"A target paragraph for review."
    replacement = b"A revised target paragraph for review."

    result = replace_docx_fragment(source, before.decode(), replacement.decode())

    assert source != result
    assert b"A target paragraph for review." in _part(source, "word/document.xml")
    assert replacement.decode() in extract_docx_text(result)
    assert before.decode() not in extract_docx_text(result)
    assert "Unaffected paragraph." in extract_docx_text(result)
    assert "Keep this paragraph." in extract_docx_text(result)
    assert _part(source, "word/document.xml") != _part(result, "word/document.xml")
    source_root = ET.fromstring(_part(source, "word/document.xml"))
    result_root = ET.fromstring(_part(result, "word/document.xml"))
    source_paragraphs = list(source_root.iter(f"{{{WORD_NS}}}p"))
    result_paragraphs = list(result_root.iter(f"{{{WORD_NS}}}p"))
    assert _run_properties(source_paragraphs[3]) == _run_properties(result_paragraphs[3])
    source_table = source_root.find(f".//{{{WORD_NS}}}tbl")
    result_table = result_root.find(f".//{{{WORD_NS}}}tbl")
    assert ET.tostring(source_table) == ET.tostring(result_table)
    assert _part(source, "word/styles.xml") == _part(result, "word/styles.xml")


def test_missing_or_ambiguous_fragment_fails_closed():
    source = build_demo_docx("Policy", "First target.\n\nSecond target.")
    with pytest.raises(DocxError, match="не найден"):
        replace_docx_fragment(source, "Not present", "Replacement")

    duplicate = build_demo_docx("Policy", "Repeated phrase.\n\nRepeated phrase.")
    with pytest.raises(DocxError, match="неоднозначно"):
        replace_docx_fragment(duplicate, "Repeated phrase.", "Unique phrase.")


def test_fragment_split_across_formatted_runs_is_not_modified():
    source = build_demo_docx("Policy", "A target phrase.")
    document = _part(source, "word/document.xml")
    document = document.replace(
        b"<w:r><w:t>A target phrase.</w:t></w:r>",
        b"<w:r><w:t>A </w:t></w:r><w:r><w:rPr><w:b/></w:rPr><w:t>target phrase.</w:t></w:r>",
        1,
    )
    split_source = _replace_part(source, "word/document.xml", document)

    with pytest.raises(DocxError, match="разбит"):
        replace_docx_fragment(split_source, "A target phrase.", "New phrase.")
    assert _part(split_source, "word/document.xml") == document


def _part(docx: bytes, name: str) -> bytes:
    with ZipFile(BytesIO(docx)) as archive:
        return archive.read(name)


def _replace_part(docx: bytes, name: str, replacement: bytes) -> bytes:
    output = BytesIO()
    with ZipFile(BytesIO(docx)) as source, ZipFile(output, "w") as target:
        for item in source.infolist():
            target.writestr(item, replacement if item.filename == name else source.read(item))
    return output.getvalue()


def _run_properties(paragraph: ET.Element) -> bytes | None:
    run_properties = paragraph.find(f".//{{{WORD_NS}}}rPr")
    return ET.tostring(run_properties) if run_properties is not None else None
