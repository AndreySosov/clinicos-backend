from __future__ import annotations

import hashlib
import shutil
import subprocess
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from regulations.infrastructure.docx_files import (
    WORD_NS,
    DocxError,
    build_demo_docx,
    extract_docx_text,
    replace_docx_fragment,
)

LIVE_DOCX_FIXTURE = Path(__file__).parent / "fixtures" / "docx" / "routerai_live_659_candidate.docx"
LIBREOFFICE = shutil.which("soffice") or shutil.which("libreoffice")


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


@pytest.mark.skipif(LIBREOFFICE is None, reason="LibreOffice is not installed")
def test_saved_live_docx_opens_saves_and_reopens_in_libreoffice(tmp_path):
    profile = tmp_path / "lo-profile"
    profile_uri = profile.as_uri()

    def convert(source: Path, target_format: str, output_dir: Path) -> Path:
        output_dir.mkdir(parents=True, exist_ok=True)
        completed = subprocess.run(
            [
                LIBREOFFICE,
                "--headless",
                f"-env:UserInstallation={profile_uri}",
                "--convert-to",
                target_format,
                "--outdir",
                str(output_dir),
                str(source),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
        suffix = target_format.split(":", maxsplit=1)[0]
        result = output_dir / f"{source.stem}.{suffix}"
        assert completed.returncode == 0, completed.stderr or completed.stdout
        assert result.is_file(), completed.stderr or completed.stdout
        return result

    original_bytes = LIVE_DOCX_FIXTURE.read_bytes()
    original_digest = hashlib.sha256(original_bytes).hexdigest()
    candidate = tmp_path / LIVE_DOCX_FIXTURE.name
    candidate.write_bytes(original_bytes)

    odt = convert(candidate, "odt", tmp_path / "odt")
    resaved_docx = convert(odt, "docx:Office Open XML Text", tmp_path / "resaved")
    resaved_text = extract_docx_text(resaved_docx.read_bytes())
    assert "действующими на дату оказания услуг" in resaved_text
    convert(resaved_docx, "pdf", tmp_path / "reopened")
    assert hashlib.sha256(LIVE_DOCX_FIXTURE.read_bytes()).hexdigest() == original_digest

    synthetic = tmp_path / "synthetic.docx"
    synthetic.write_bytes(build_demo_docx("Порядок клиники", "Абзац для совместимости."))
    convert(synthetic, "pdf", tmp_path / "synthetic-pdf")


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
