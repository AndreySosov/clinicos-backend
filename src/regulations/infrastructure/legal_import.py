from __future__ import annotations

import hashlib
import io
import json
import re
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from regulations.infrastructure.document_processing import extract_pdf_text
from regulations.infrastructure.models import (
    LegalActRelationRow,
    LegalActRow,
    LegalActVersionRow,
    PublicationRow,
    WatchlistRow,
)
from regulations.infrastructure.source_pravo import _ArchiveItem, _pdf_url_from_page
from regulations.infrastructure.storage import FileArtifactStore

ALLOWED_HOSTS = {
    "publication.pravo.gov.ru",
    "pravo.gov.ru",
    "minzdrav.gov.ru",
    "mintrud.gov.ru",
    "roszdravnadzor.gov.ru",
}
USER_AGENT = "ClinicOS legal archive/1.0"
_ROBOTS: dict[str, RobotFileParser] = {}


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.parts.append(data.strip())


def _decode_html(body: bytes) -> str:
    header = body[:4096].decode("ascii", errors="ignore")
    match = re.search(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", header, re.IGNORECASE)
    encoding = match.group(1) if match else "utf-8-sig"
    try:
        return body.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        return body.decode("utf-8-sig", errors="replace")


def _extract_docx_text(body: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paragraphs = []
    for paragraph in root.findall(".//w:p", namespace):
        value = "".join(node.text or "" for node in paragraph.findall(".//w:t", namespace))
        if value.strip():
            paragraphs.append(value.strip())
    return "\n".join(paragraphs)


def _extract_rtf_text(body: bytes) -> str:
    header = body[:256].decode("ascii", errors="ignore")
    codepage_match = re.search(r"\\ansicpg(\d+)", header)
    codepage = f"cp{codepage_match.group(1)}" if codepage_match else "cp1252"
    text = _strip_rtf_destinations(body.decode(codepage, errors="replace"))
    text = re.sub(r"\\bin\d+[^\\{}]*", "", text)
    text = re.sub(
        r"\\'([0-9a-fA-F]{2})",
        lambda match: bytes([int(match.group(1), 16)]).decode(codepage, errors="replace"),
        text,
    )
    text = re.sub(
        r"\\u(-?\d+)\??",
        lambda match: chr(int(match.group(1)) % 65536),
        text,
    )
    text = re.sub(r"\{\\\*[^{}]*\}", "", text)
    text = re.sub(r"\\(?:par|line|row|page)\b ?", "\n", text)
    text = re.sub(r"\\tab\b ?", "\t", text)
    text = re.sub(r"\\[{}\\]", "", text)
    text = re.sub(r"\\[~_-]", " ", text)
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", text)
    text = text.replace("{", " ").replace("}", " ")
    return re.sub(r"[ \t\r\f\v]+", " ", text).strip()


def _strip_rtf_destinations(text: str) -> str:
    ignored = {
        "colortbl",
        "datastore",
        "fonttbl",
        "generator",
        "info",
        "listoverridetable",
        "listtable",
        "stylesheet",
        "themedata",
        "xmlnstbl",
    }
    result: list[str] = []
    index = 0
    while index < len(text):
        if text[index] != "{":
            result.append(text[index])
            index += 1
            continue
        destination = re.match(r"\{\\(?:\*\\)?([a-zA-Z]+)\b", text[index:])
        if destination and destination.group(1).lower() in ignored:
            depth = 1
            index += 1
            while index < len(text) and depth:
                if text[index] == "\\":
                    index += 2
                    continue
                if text[index] == "{":
                    depth += 1
                elif text[index] == "}":
                    depth -= 1
                index += 1
            continue
        result.append(text[index])
        index += 1
    return "".join(result)


def _decode_plain_text(body: bytes) -> str:
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return body.decode("cp1251", errors="replace")


def _download(url: str) -> tuple[bytes, str, str]:
    host = urlsplit(url).hostname
    if host not in ALLOWED_HOSTS:
        raise ValueError(f"official source host is not allowlisted: {host or 'missing'}")
    _ensure_allowed(url)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        final_url = response.geturl()
        if urlsplit(final_url).hostname not in ALLOWED_HOSTS:
            raise ValueError("official source redirected outside the allowlist")
        _ensure_allowed(final_url)
        body = response.read(60 * 1024 * 1024 + 1)
        if len(body) > 60 * 1024 * 1024:
            raise ValueError("official source file exceeds 60 MiB")
        return body, response.headers.get_content_type(), final_url


def _ensure_allowed(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or parts.hostname not in ALLOWED_HOSTS:
        raise ValueError(f"unsupported official source URL: {url}")
    origin = f"{parts.scheme}://{parts.netloc}"
    parser = _ROBOTS.get(origin)
    if parser is None:
        robots_url = f"{origin}/robots.txt"
        request = urllib.request.Request(robots_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=20) as response:
            final_url = response.geturl()
            if urlsplit(final_url).hostname != parts.hostname:
                raise ValueError("robots.txt redirected outside the official source host")
            content = response.read(512 * 1024 + 1)
        if len(content) > 512 * 1024:
            raise ValueError("official source robots.txt exceeds 512 KiB")
        parser = RobotFileParser(robots_url)
        parser.parse(content.decode("utf-8-sig", errors="replace").splitlines())
        _ROBOTS[origin] = parser
    if not parser.can_fetch(USER_AGENT, url):
        raise ValueError(f"official source robots.txt disallows access to {url}")


def _fetch_document(url: str, external_id: str) -> tuple[bytes, str, str]:
    body, media_type, final_url = _download(url)
    if media_type in {"application/zip", "application/octet-stream"} and body.startswith(b"PK"):
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                if "word/document.xml" in archive.namelist():
                    return (
                        body,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        final_url,
                    )
        except zipfile.BadZipFile:
            pass
    if body.lstrip().startswith(b"{\\rtf"):
        return body, "application/rtf", final_url
    if "pdf" in media_type or body.startswith(b"%PDF-"):
        return body, "application/pdf", final_url
    if "html" not in media_type and not body.lstrip().startswith(b"<"):
        return body, media_type, final_url
    if urlsplit(final_url).hostname == "publication.pravo.gov.ru":
        pdf_url = _pdf_url_from_page(_ArchiveItem(external_id, "", final_url), body)
        pdf, pdf_type, final_pdf_url = _download(pdf_url)
        if "pdf" not in pdf_type and not pdf.startswith(b"%PDF-"):
            raise ValueError("official document link did not return a PDF")
        return pdf, "application/pdf", final_pdf_url
    return body, "text/html", final_url


def preview(
    catalog: list[dict], *, act_id: str | None = None, category: str | None = None
) -> list[dict]:
    matches = [
        item
        for item in catalog
        if (act_id is None or item["id"] == act_id or item.get("number") == act_id)
        and (category is None or category in item["categories"])
    ]
    if act_id is not None and not matches:
        raise ValueError(f"catalog act was not found: {act_id}")
    if act_id is not None and len(matches) > 1:
        raise ValueError(f"act number is ambiguous; use a catalog id: {act_id}")
    return matches


def _merge_legacy_alias(
    session: Session, canonical: LegalActRow, source_publication_id: str
) -> LegalActRow:
    legacy = session.scalar(
        select(LegalActRow).where(LegalActRow.external_id == source_publication_id)
    )
    if legacy is None or legacy.id == canonical.id:
        return canonical
    for row in session.scalars(select(WatchlistRow).where(WatchlistRow.act_id == canonical.id)):
        existing = session.scalar(select(WatchlistRow).where(WatchlistRow.act_id == legacy.id))
        if existing is None:
            row.act_id = legacy.id
        else:
            session.delete(row)
    for row in session.scalars(
        select(LegalActVersionRow).where(LegalActVersionRow.act_id == canonical.id)
    ):
        row.act_id = legacy.id
    for row in session.scalars(
        select(PublicationRow).where(PublicationRow.affected_act_id == canonical.id)
    ):
        row.affected_act_id = legacy.id
    for relation in list(
        session.scalars(
            select(LegalActRelationRow).where(
                (LegalActRelationRow.source_act_id == canonical.id)
                | (LegalActRelationRow.target_act_id == canonical.id)
            )
        )
    ):
        new_source = legacy.id if relation.source_act_id == canonical.id else relation.source_act_id
        new_target = legacy.id if relation.target_act_id == canonical.id else relation.target_act_id
        duplicate = session.scalar(
            select(LegalActRelationRow.id).where(
                LegalActRelationRow.source_act_id == new_source,
                LegalActRelationRow.target_act_id == new_target,
                LegalActRelationRow.relation_type == relation.relation_type,
            )
        )
        if duplicate is not None and duplicate != relation.id:
            session.delete(relation)
        else:
            relation.source_act_id = new_source
            relation.target_act_id = new_target
    legacy.title = canonical.title or legacy.title
    legacy.act_type = canonical.act_type or legacy.act_type
    legacy.number = canonical.number or legacy.number
    legacy.adopted_on = canonical.adopted_on or legacy.adopted_on
    legacy.issuing_authority = canonical.issuing_authority or legacy.issuing_authority
    legacy.jurisdiction = canonical.jurisdiction or legacy.jurisdiction
    legacy.categories = sorted(set((legacy.categories or []) + (canonical.categories or [])))
    legacy.article_refs = sorted(set((legacy.article_refs or []) + (canonical.article_refs or [])))
    legacy.official_source_url = canonical.official_source_url or legacy.official_source_url
    legacy.legal_status = canonical.legal_status or legacy.legal_status
    legacy.verification_status = canonical.verification_status or legacy.verification_status
    legacy.last_checked_at = canonical.last_checked_at or legacy.last_checked_at
    session.delete(canonical)
    session.flush()
    return legacy


def import_catalog(
    session: Session,
    catalog: list[dict],
    artifact_store: FileArtifactStore,
    *,
    act_id: str | None = None,
    category: str | None = None,
    fetch_sources: bool = True,
) -> dict:
    selected = preview(catalog, act_id=act_id, category=category)
    report = {
        "selected": len(selected),
        "acts_created": 0,
        "versions_created": 0,
        "relations_created": 0,
        "errors": [],
    }
    for item in selected:
        try:
            act = session.scalar(select(LegalActRow).where(LegalActRow.external_id == item["id"]))
            if act is None and item.get("number"):
                act = session.scalar(
                    select(LegalActRow).where(LegalActRow.external_id == item["number"])
                )
            if act is None and item.get("source_publication_id"):
                act = session.scalar(
                    select(LegalActRow).where(
                        LegalActRow.external_id == item["source_publication_id"]
                    )
                )
            if act is None and item.get("number") and item.get("adopted_on"):
                act = session.scalar(
                    select(LegalActRow).where(
                        LegalActRow.number == item["number"],
                        LegalActRow.adopted_on == date.fromisoformat(item["adopted_on"]),
                    )
                )
            elif act is None and item.get("number") and not item.get("adopted_on"):
                number_matches = list(
                    session.scalars(
                        select(LegalActRow).where(LegalActRow.number == item["number"]).limit(2)
                    )
                )
                if len(number_matches) == 1:
                    act = number_matches[0]
            elif act is not None and item.get("source_publication_id"):
                act = _merge_legacy_alias(session, act, item["source_publication_id"])
            if act is None:
                act = LegalActRow(
                    id=uuid4(),
                    external_id=item["id"],
                    title=item["official_title"],
                    act_type=item.get("act_type"),
                    number=item.get("number"),
                    adopted_on=date.fromisoformat(item["adopted_on"])
                    if item.get("adopted_on")
                    else None,
                    issuing_authority=item.get("issuing_authority"),
                    jurisdiction=item.get("jurisdiction", "federal"),
                    categories=item.get("categories", []),
                    article_refs=item.get("article_refs", []),
                    official_source_url=item.get("source_url"),
                    legal_status=item.get("legal_status", "unknown"),
                    verification_status=item.get("verification_status", "unverified"),
                )
                session.add(act)
                session.flush()
                report["acts_created"] += 1
            else:
                act.title = item["official_title"]
                act.act_type = item.get("act_type") or act.act_type
                act.number = item.get("number") or act.number
                act.adopted_on = (
                    date.fromisoformat(item["adopted_on"])
                    if item.get("adopted_on")
                    else act.adopted_on
                )
                act.issuing_authority = item.get("issuing_authority") or act.issuing_authority
                act.jurisdiction = item.get("jurisdiction", act.jurisdiction)
                act.categories = sorted(set((act.categories or []) + item.get("categories", [])))
                act.article_refs = sorted(
                    set((act.article_refs or []) + item.get("article_refs", []))
                )
                act.official_source_url = item.get("source_url") or act.official_source_url
                act.legal_status = item.get("legal_status", act.legal_status)
                act.verification_status = item.get("verification_status", act.verification_status)

            for alias_id in item.get("legacy_alias_ids", []):
                act = _merge_legacy_alias(session, act, alias_id)

            if item.get("monitor"):
                existing_watch = session.scalar(
                    select(WatchlistRow).where(WatchlistRow.act_id == act.id)
                )
                if existing_watch is None:
                    session.add(WatchlistRow(id=uuid4(), act_id=act.id, enabled=True))

            if not fetch_sources:
                session.flush()
                session.commit()
                continue

            if item.get("source_url"):
                try:
                    original, media_type, final_url = _fetch_document(
                        item["source_url"], item.get("source_publication_id") or ""
                    )
                    digest = hashlib.sha256(original).hexdigest()
                    version_exists = session.scalar(
                        select(LegalActVersionRow).where(
                            LegalActVersionRow.act_id == act.id,
                            LegalActVersionRow.content_sha256 == digest,
                        )
                    )
                    if version_exists is None or (
                        not version_exists.text_content
                        and version_exists.completeness_status != "full"
                    ):
                        text_content = None
                        completeness = "extraction_failed"
                        if media_type == "application/pdf":
                            import tempfile

                            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
                                handle.write(original)
                                temp_path = Path(handle.name)
                            try:
                                extracted = extract_pdf_text(temp_path)
                            finally:
                                temp_path.unlink(missing_ok=True)
                            text_content = extracted.text if extracted.text.strip() else None
                            completeness = "full" if text_content else extracted.status
                        elif media_type == "text/html":
                            parser = _TextParser()
                            parser.feed(_decode_html(original))
                            text_content = (
                                re.sub(r"\s+", " ", " ".join(parser.parts)).strip() or None
                            )
                            completeness = "full" if text_content else "extraction_failed"
                        elif media_type in {
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                            "application/msword",
                        }:
                            text_content = _extract_docx_text(original)
                            completeness = "full" if text_content else "extraction_failed"
                        elif media_type in {"application/rtf", "text/rtf", "application/x-rtf"}:
                            text_content = _extract_rtf_text(original)
                            completeness = "full" if text_content else "extraction_failed"
                        elif media_type.startswith("text/"):
                            text_content = _decode_plain_text(original).strip() or None
                            completeness = "full" if text_content else "extraction_failed"
                        version_kind = item.get("version_kind", "initial_publication")
                        if version_exists is not None:
                            version_exists.text_content = text_content
                            version_exists.completeness_status = completeness
                        else:
                            same_text_version = None
                            if text_content:
                                normalized_text = re.sub(r"\s+", " ", text_content).strip()
                                same_text_version = next(
                                    (
                                        row.id
                                        for row in session.scalars(
                                            select(LegalActVersionRow).where(
                                                LegalActVersionRow.act_id == act.id,
                                                LegalActVersionRow.version_kind == version_kind,
                                            )
                                        )
                                        if row.text_content
                                        and re.sub(r"\s+", " ", row.text_content).strip()
                                        == normalized_text
                                    ),
                                    None,
                                )
                            if same_text_version is None:
                                path = artifact_store.put(original, digest)
                                session.add(
                                    LegalActVersionRow(
                                        id=uuid4(),
                                        act_id=act.id,
                                        valid_from=date.fromisoformat(item["effective_on"])
                                        if item.get("effective_on")
                                        else None,
                                        valid_through=date.fromisoformat(item["valid_through"])
                                        if item.get("valid_through")
                                        else None,
                                        text_content=text_content,
                                        original_path=str(path),
                                        source_url=final_url,
                                        content_sha256=digest,
                                        retrieved_at=datetime.now(UTC),
                                        verification_status=(
                                            "http_origin_unconfirmed"
                                            if urlsplit(final_url).scheme == "http"
                                            else item.get("verification_status", "source_verified")
                                        ),
                                        completeness_status=completeness,
                                        version_kind=version_kind,
                                    )
                                )
                                report["versions_created"] += 1
                    act.last_checked_at = datetime.now(UTC)
                except Exception as exc:
                    act.last_checked_at = datetime.now(UTC)
                    report["errors"].append({"act_id": item["id"], "reason": str(exc)[:500]})
            else:
                report["errors"].append(
                    {"act_id": item["id"], "reason": "no verified official source URL in catalog"}
                )
            session.flush()
            session.commit()
        except Exception as exc:
            session.rollback()
            report["errors"].append({"act_id": item["id"], "reason": str(exc)[:500]})
    for item in selected:
        source = session.scalar(select(LegalActRow).where(LegalActRow.external_id == item["id"]))
        if source is None and item.get("number"):
            source = session.scalar(
                select(LegalActRow).where(LegalActRow.external_id == item["number"])
            )
        if source is None and item.get("source_publication_id"):
            source = session.scalar(
                select(LegalActRow).where(LegalActRow.external_id == item["source_publication_id"])
            )
        for relation in item.get("relations", []):
            target = session.scalar(
                select(LegalActRow).where(LegalActRow.external_id == relation["target_id"])
            )
            target_item = next(
                (entry for entry in catalog if entry["id"] == relation["target_id"]), None
            )
            if target is None and target_item and target_item.get("number"):
                target = session.scalar(
                    select(LegalActRow).where(LegalActRow.external_id == target_item["number"])
                )
            if target is None and target_item and target_item.get("source_publication_id"):
                target = session.scalar(
                    select(LegalActRow).where(
                        LegalActRow.external_id == target_item["source_publication_id"]
                    )
                )
            if source is None or target is None:
                report["errors"].append(
                    {
                        "act_id": item["id"],
                        "reason": f"relation target not imported: {relation['target_id']}",
                    }
                )
                continue
            existing = session.scalar(
                select(LegalActRelationRow.id).where(
                    LegalActRelationRow.source_act_id == source.id,
                    LegalActRelationRow.target_act_id == target.id,
                    LegalActRelationRow.relation_type == relation["relation_type"],
                )
            )
            if existing is None:
                session.add(
                    LegalActRelationRow(
                        id=uuid4(),
                        source_act_id=source.id,
                        target_act_id=target.id,
                        relation_type=relation["relation_type"],
                        source_url=relation["source_url"],
                        verified_at=datetime.now(UTC),
                    )
                )
                report["relations_created"] += 1
    session.commit()
    report["database_counts"] = {
        "acts": session.scalar(select(func.count()).select_from(LegalActRow)),
        "watchlist": session.scalar(select(func.count()).select_from(WatchlistRow)),
        "versions": session.scalar(select(func.count()).select_from(LegalActVersionRow)),
        "relations": session.scalar(select(func.count()).select_from(LegalActRelationRow)),
    }
    return report


def load_catalog(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["acts"]
