from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from regulations.domain import (
    CheckResult,
    CheckStatus,
    LinkState,
    SourceCheck,
)
from regulations.ports import LegalSourcePort, RegulationsRepository


def create_watch(repository: RegulationsRepository, act_id):
    return repository.add_watch(act_id)


def check_source(
    repository: RegulationsRepository,
    source: LegalSourcePort,
    artifact_store,
    *,
    from_date: date | None = None,
    through_date: date | None = None,
    candidate_processor=None,
    publication_handler: Callable[[UUID], None] | None = None,
    record_check: bool = True,
) -> CheckResult:
    started = datetime.now(UTC)
    check_id = uuid4()
    count = 0
    try:
        watched = repository.list_watched_acts()
        catalog_acts = repository.list_catalog_acts()
        by_external_id: dict[str, list] = {}
        for act in watched:
            by_external_id.setdefault(act.external_id, []).append(act)
        last_coverage = repository.last_coverage_through(source.name)
        known_external_ids = repository.list_publication_external_ids(source.name)
        batch = source.fetch_publications(
            since=last_coverage,
            from_date=from_date,
            through_date=through_date,
            watchlist=watched,
            catalog_acts=catalog_acts,
            known_external_ids=known_external_ids,
        )
        for item in batch.publications:
            digest = hashlib.sha256(item.payload).hexdigest()
            dedup_key = f"id:{item.external_id}" if item.external_id else f"sha256:{digest}"
            if repository.has_publication(source.name, dedup_key):
                continue
            artifact_path = artifact_store.put(item.payload, digest)
            matches = {
                act.id: act
                for external_id in item.related_act_external_ids
                for act in by_external_id.get(external_id, [])
            }
            if len(matches) == 1:
                link_state = LinkState.LINKED
                affected_act_id = next(iter(matches))
                processing_state = "stored"
            elif (
                len(matches) > 1
                or item.source_metadata.get("candidate_act_external_ids")
                or item.source_metadata.get("triage_status") in {"candidate", "uncertain"}
            ):
                link_state = LinkState.NEEDS_REVIEW
                affected_act_id = None
                processing_state = "needs_review"
            else:
                link_state = LinkState.UNLINKED
                affected_act_id = None
                processing_state = "unlinked"
            source_metadata = dict(item.source_metadata)
            needs_full_text_analysis = source_metadata.get("triage_status") in {
                "candidate",
                "uncertain",
            }
            if needs_full_text_analysis and not source_metadata.get("document_fetched", True):
                source_metadata["analysis_status"] = "deferred_original_fetch_failed"
                source_metadata["processing_error"] = source_metadata.get(
                    "document_fetch_error"
                )
                processing_state = "needs_review"
                link_state = LinkState.NEEDS_REVIEW
            elif needs_full_text_analysis and candidate_processor:
                try:
                    source_metadata, processing_state = candidate_processor(
                        path=artifact_path,
                        source_metadata=source_metadata,
                        watched_acts=catalog_acts,
                        publication_id=item.external_id or "",
                        publication_url=item.source_url or "",
                    )
                    link_state = LinkState.NEEDS_REVIEW
                    affected_act_id = None
                except Exception as exc:
                    source_metadata["analysis_status"] = "failed"
                    source_metadata["analysis_error"] = {
                        "code": type(exc).__name__,
                        "message": str(exc)[:1500],
                    }
                    processing_state = "extraction_failed"
            elif needs_full_text_analysis:
                source_metadata["analysis_status"] = "not_configured"
            publication_id = repository.add_publication(
                {
                    "source_name": item.source_name,
                    "external_id": item.external_id,
                    "dedup_key": dedup_key,
                    "kind": item.kind.value,
                    "link_state": link_state.value,
                    "affected_act_id": affected_act_id,
                    "source_url": item.source_url,
                    "published_on": item.published_on,
                    "effective_on": item.effective_on,
                    "artifact_sha256": digest,
                    "artifact_path": str(artifact_path),
                    "detected_at": datetime.now(UTC),
                    "processing_state": processing_state,
                    "source_metadata": source_metadata,
                }
            )
            if publication_handler is not None:
                publication_handler(publication_id)
            count += 1
        if batch.coverage_state == "incomplete":
            status = CheckStatus.INCOMPLETE_COVERAGE
        elif count:
            status = CheckStatus.PUBLICATIONS_FOUND
        else:
            status = CheckStatus.CHECKED_NO_CHANGES
        result = SourceCheck(
            id=check_id,
            source_name=source.name,
            status=status,
            started_at=started,
            finished_at=datetime.now(UTC),
            publication_count=count,
            coverage_start=batch.coverage_start,
            coverage_through=batch.coverage_through,
            coverage_state=batch.coverage_state,
            coverage_message=batch.coverage_message,
        )
    except Exception as exc:
        result = SourceCheck(
            id=check_id,
            source_name=source.name,
            status=CheckStatus.FAILED,
            started_at=started,
            finished_at=datetime.now(UTC),
            publication_count=count,
            error_code=type(exc).__name__,
            error_message=str(exc)[:1000],
            coverage_state="unavailable",
        )
    if record_check:
        repository.add_check(result)
    return CheckResult(
        id=result.id,
        status=result.status,
        publication_count=result.publication_count,
        error_message=result.error_message,
        coverage_start=result.coverage_start,
        coverage_through=result.coverage_through,
        coverage_state=result.coverage_state,
        coverage_message=result.coverage_message,
        requested_from=from_date,
        requested_through=through_date,
    )
