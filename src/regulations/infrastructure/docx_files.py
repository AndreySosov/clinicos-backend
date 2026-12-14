from __future__ import annotations

import html
import re
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
W_P = f"{{{WORD_NS}}}p"
W_T = f"{{{WORD_NS}}}t"
W_TBL = f"{{{WORD_NS}}}tbl"
W_TAB = f"{{{WORD_NS}}}tab"
W_BR = f"{{{WORD_NS}}}br"

ET.register_namespace("w", WORD_NS)
ET.register_namespace("r", REL_NS)

_TEXT_RUN = re.compile(rb"(<w:t(?:\s+[^>]*)?>)(.*?)(</w:t>)", re.DOTALL)
_DOCUMENT_PART = "word/document.xml"


class DocxError(ValueError):
    """The DOCX is invalid or its requested edit is outside the supported PoC subset."""


def build_demo_docx(title: str, content: str) -> bytes:
    """Create a small valid DOCX fixture with formatted paragraphs and a table."""
    document = ET.Element(f"{{{WORD_NS}}}document")
    body = ET.SubElement(document, f"{{{WORD_NS}}}body")
    _append_paragraph(body, title, style="Title", bold=True)
    paragraphs = [paragraph for paragraph in content.split("\n\n") if paragraph]
    for index, paragraph in enumerate(paragraphs):
        _append_paragraph(body, paragraph, italic=index == 2)
    _append_demo_table(body)
    section = ET.SubElement(body, f"{{{WORD_NS}}}sectPr")
    ET.SubElement(
        section, f"{{{WORD_NS}}}pgSz", {f"{{{WORD_NS}}}w": "11906", f"{{{WORD_NS}}}h": "16838"}
    )
    document_xml = ET.tostring(document, encoding="utf-8", xml_declaration=True)

    content_types = ET.Element(f"{{{CONTENT_NS}}}Types")
    ET.SubElement(
        content_types,
        f"{{{CONTENT_NS}}}Default",
        {
            "Extension": "rels",
            "ContentType": "application/vnd.openxmlformats-package.relationships+xml",
        },
    )
    ET.SubElement(
        content_types,
        f"{{{CONTENT_NS}}}Default",
        {"Extension": "xml", "ContentType": "application/xml"},
    )
    ET.SubElement(
        content_types,
        f"{{{CONTENT_NS}}}Override",
        {
            "PartName": "/word/document.xml",
            "ContentType": (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
            ),
        },
    )
    ET.SubElement(
        content_types,
        f"{{{CONTENT_NS}}}Override",
        {
            "PartName": "/word/styles.xml",
            "ContentType": (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"
            ),
        },
    )
    root_rels = ET.Element(f"{{{PKG_REL_NS}}}Relationships")
    ET.SubElement(
        root_rels,
        f"{{{PKG_REL_NS}}}Relationship",
        {
            "Id": "rId1",
            "Type": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
            "Target": "word/document.xml",
        },
    )
    doc_rels = ET.Element(f"{{{PKG_REL_NS}}}Relationships")
    ET.SubElement(
        doc_rels,
        f"{{{PKG_REL_NS}}}Relationship",
        {
            "Id": "rId1",
            "Type": "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles",
            "Target": "styles.xml",
        },
    )
    styles = ET.Element(f"{{{WORD_NS}}}styles")
    normal = ET.SubElement(
        styles,
        f"{{{WORD_NS}}}style",
        {f"{{{WORD_NS}}}type": "paragraph", f"{{{WORD_NS}}}styleId": "Normal"},
    )
    ET.SubElement(normal, f"{{{WORD_NS}}}name", {f"{{{WORD_NS}}}val": "Normal"})
    title_style = ET.SubElement(
        styles,
        f"{{{WORD_NS}}}style",
        {f"{{{WORD_NS}}}type": "paragraph", f"{{{WORD_NS}}}styleId": "Title"},
    )
    ET.SubElement(title_style, f"{{{WORD_NS}}}name", {f"{{{WORD_NS}}}val": "Title"})
    ET.SubElement(title_style, f"{{{WORD_NS}}}basedOn", {f"{{{WORD_NS}}}val": "Normal"})
    ET.SubElement(title_style, f"{{{WORD_NS}}}qFormat")

    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            ET.tostring(content_types, encoding="utf-8", xml_declaration=True),
        )
        archive.writestr(
            "_rels/.rels", ET.tostring(root_rels, encoding="utf-8", xml_declaration=True)
        )
        archive.writestr(_DOCUMENT_PART, document_xml)
        archive.writestr(
            "word/_rels/document.xml.rels",
            ET.tostring(doc_rels, encoding="utf-8", xml_declaration=True),
        )
        archive.writestr(
            "word/styles.xml", ET.tostring(styles, encoding="utf-8", xml_declaration=True)
        )
    return buffer.getvalue()


def build_standalone_docx(title: str, content: str) -> bytes:
    """Build a simple standalone output without the demo-only sample table."""
    source_bytes = build_demo_docx(title, content)
    root, _ = _open_document(source_bytes)
    parents = {child: parent for parent in root.iter() for child in parent}
    for table in list(root.iter(W_TBL)):
        parent = parents.get(table)
        if parent is not None:
            parent.remove(table)
    updated_xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    output = BytesIO()
    with ZipFile(BytesIO(source_bytes), "r") as source, ZipFile(
        output, "w", ZIP_DEFLATED
    ) as target:
        for item in source.infolist():
            data = updated_xml if item.filename == _DOCUMENT_PART else source.read(item.filename)
            target.writestr(item, data)
    result = output.getvalue()
    extracted = extract_docx_text(result)
    if content not in extracted or "Таблица для проверки чтения DOCX" in extracted:
        raise DocxError("Проверка результата DOCX не подтвердила новый документ")
    return result


def extract_docx_text(docx_bytes: bytes) -> str:
    """Extract body paragraphs and table-cell paragraphs in document order."""
    root, _ = _open_document(docx_bytes)
    paragraphs = []
    for paragraph in root.iter(W_P):
        text = _paragraph_text(paragraph)
        if text:
            paragraphs.append(text)
    return "\n\n".join(paragraphs)


def replace_docx_fragment(docx_bytes: bytes, before_text: str, after_text: str) -> bytes:
    """Replace one exact fragment contained in one Word text run, preserving package markup."""
    if not before_text or not after_text.strip():
        raise DocxError("Для DOCX-правки нужны непустые исходный и новый фрагменты")
    root, document_xml = _open_document(docx_bytes)
    matching_paragraphs = [
        paragraph for paragraph in root.iter(W_P) if _paragraph_text(paragraph).count(before_text)
    ]
    occurrence_count = sum(
        _paragraph_text(paragraph).count(before_text) for paragraph in matching_paragraphs
    )
    if occurrence_count == 0:
        raise DocxError("Исходный фрагмент не найден в DOCX; файл не изменён")
    if occurrence_count != 1:
        raise DocxError("Исходный фрагмент встречается неоднозначно; файл не изменён")

    paragraph = matching_paragraphs[0]
    matching_runs = [node for node in paragraph.iter(W_T) if (node.text or "").count(before_text)]
    if len(matching_runs) != 1 or (matching_runs[0].text or "").count(before_text) != 1:
        raise DocxError(
            "Фрагмент разбит между форматированными частями Word; "
            "безопасная правка не поддерживается"
        )

    replacement_count = 0

    def replace_run(match: re.Match[bytes]) -> bytes:
        nonlocal replacement_count
        text = html.unescape(match.group(2).decode("utf-8"))
        count = text.count(before_text)
        if count == 0:
            return match.group(0)
        if count != 1 or replacement_count:
            raise DocxError("Исходный фрагмент встречается неоднозначно; файл не изменён")
        replacement_count += 1
        opening = match.group(1)
        if (after_text[:1].isspace() or after_text[-1:].isspace()) and b"xml:space" not in opening:
            opening = opening[:-1] + b' xml:space="preserve">'
        updated_text = html.escape(text.replace(before_text, after_text, 1), quote=False).encode(
            "utf-8"
        )
        return opening + updated_text + match.group(3)

    updated_xml = _TEXT_RUN.sub(replace_run, document_xml)
    if replacement_count != 1:
        raise DocxError("Исходный фрагмент не найден в поддерживаемом текстовом элементе")

    output = BytesIO()
    with ZipFile(BytesIO(docx_bytes), "r") as source, ZipFile(output, "w") as target:
        for item in source.infolist():
            data = updated_xml if item.filename == _DOCUMENT_PART else source.read(item.filename)
            target.writestr(item, data)
    updated_docx = output.getvalue()
    if after_text not in extract_docx_text(updated_docx):
        raise DocxError("Проверка результата DOCX не подтвердила предложенный фрагмент")
    return updated_docx


def validate_docx(docx_bytes: bytes) -> None:
    _open_document(docx_bytes)


def _open_document(docx_bytes: bytes) -> tuple[ET.Element, bytes]:
    try:
        with ZipFile(BytesIO(docx_bytes), "r") as archive:
            names = set(archive.namelist())
            required = {"[Content_Types].xml", "_rels/.rels", _DOCUMENT_PART}
            if not required <= names or archive.testzip() is not None:
                raise DocxError("Файл не является корректным DOCX-пакетом")
            document_xml = archive.read(_DOCUMENT_PART)
        root = ET.fromstring(document_xml)
    except (BadZipFile, KeyError, ET.ParseError) as exc:
        raise DocxError("Не удалось прочитать DOCX; исходный файл не изменён") from exc
    if root.tag != f"{{{WORD_NS}}}document":
        raise DocxError("В DOCX отсутствует основной документ Word")
    return root, document_xml


def _paragraph_text(paragraph: ET.Element) -> str:
    pieces = []
    for node in paragraph.iter():
        if node.tag == W_T:
            pieces.append(node.text or "")
        elif node.tag == W_TAB:
            pieces.append("\t")
        elif node.tag == W_BR:
            pieces.append("\n")
    return "".join(pieces)


def _append_paragraph(
    parent: ET.Element, text: str, *, style: str | None = None, bold=False, italic=False
):
    paragraph = ET.SubElement(parent, f"{{{WORD_NS}}}p")
    if style:
        properties = ET.SubElement(paragraph, f"{{{WORD_NS}}}pPr")
        ET.SubElement(properties, f"{{{WORD_NS}}}pStyle", {f"{{{WORD_NS}}}val": style})
    run = ET.SubElement(paragraph, f"{{{WORD_NS}}}r")
    if bold or italic:
        run_properties = ET.SubElement(run, f"{{{WORD_NS}}}rPr")
        if bold:
            ET.SubElement(run_properties, f"{{{WORD_NS}}}b")
        if italic:
            ET.SubElement(run_properties, f"{{{WORD_NS}}}i")
    text_node = ET.SubElement(run, f"{{{WORD_NS}}}t")
    text_node.text = text


def _append_demo_table(body: ET.Element) -> None:
    table = ET.SubElement(body, f"{{{WORD_NS}}}tbl")
    properties = ET.SubElement(table, f"{{{WORD_NS}}}tblPr")
    borders = ET.SubElement(properties, f"{{{WORD_NS}}}tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        ET.SubElement(
            borders,
            f"{{{WORD_NS}}}{edge}",
            {
                f"{{{WORD_NS}}}val": "single",
                f"{{{WORD_NS}}}sz": "4",
                f"{{{WORD_NS}}}space": "0",
                f"{{{WORD_NS}}}color": "auto",
            },
        )
    grid = ET.SubElement(table, f"{{{WORD_NS}}}tblGrid")
    ET.SubElement(grid, f"{{{WORD_NS}}}gridCol", {f"{{{WORD_NS}}}w": "4500"})
    ET.SubElement(grid, f"{{{WORD_NS}}}gridCol", {f"{{{WORD_NS}}}w": "4500"})
    for values in (
        ("Этап", "Действие"),
        ("До договора", "Сообщить стоимость"),
        ("До обслуживания", "Ознакомить с правилами"),
    ):
        row = ET.SubElement(table, f"{{{WORD_NS}}}tr")
        for value in values:
            cell = ET.SubElement(row, f"{{{WORD_NS}}}tc")
            _append_paragraph(cell, value, bold=values[0] == "Этап")
    ET.SubElement(body, f"{{{WORD_NS}}}p")
