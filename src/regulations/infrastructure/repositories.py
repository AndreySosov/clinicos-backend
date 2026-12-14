from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from uuid import UUID, uuid4

from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from regulations.domain import LegalAct, SourceCheck, WatchEntry
from regulations.infrastructure.models import (
    LegalActRow,
    PublicationRow,
    SourceCheckRow,
    WatchlistRow,
)


class SourceCheckAlreadyRunning(RuntimeError):
    """Another ClinicOS process holds the PostgreSQL source-check lock."""


@contextmanager
def source_check_connection(engine: Engine, source_name: str) -> Iterator:
    """Hold a source-scoped PostgreSQL advisory lock for one CLI check."""
    connection = engine.connect()
    locked = False
    try:
        if engine.dialect.name == "postgresql":
            locked = bool(
                connection.scalar(
                    text("SELECT pg_try_advisory_lock(1936223854, hashtext(:source_name))"),
                    {"source_name": source_name},
                )
            )
            connection.commit()
            if not locked:
                raise SourceCheckAlreadyRunning(f"A {source_name} source check is already running.")
        yield connection
    finally:
        if locked:
            connection.execute(
                text("SELECT pg_advisory_unlock(1936223854, hashtext(:source_name))"),
                {"source_name": source_name},
            )
            connection.commit()
        connection.close()


class SqlRegulationsRepository:
    def __init__(self, session: Session):
        self.session = session

    def add_act(self, external_id: str, title: str, *, number: str | None = None) -> LegalAct:
        row = LegalActRow(id=uuid4(), external_id=external_id, title=title, number=number)
        self.session.add(row)
        self.session.flush()
        return LegalAct(
            id=row.id,
            external_id=row.external_id,
            title=row.title,
            number=row.number,
            act_type=row.act_type,
            adopted_on=row.adopted_on,
            issuing_authority=row.issuing_authority,
        )

    def find_act_by_external_id(self, external_id: str) -> LegalAct | None:
        row = self.session.scalar(select(LegalActRow).where(LegalActRow.external_id == external_id))
        return (
            LegalAct(
                id=row.id,
                external_id=row.external_id,
                title=row.title,
                number=row.number,
                act_type=row.act_type,
                adopted_on=row.adopted_on,
                issuing_authority=row.issuing_authority,
                categories=tuple(row.categories or ()),
                legal_status=row.legal_status,
            )
            if row
            else None
        )

    def list_catalog_acts(self) -> list[LegalAct]:
        rows = self.session.scalars(select(LegalActRow).order_by(LegalActRow.external_id))
        return [
            LegalAct(
                id=row.id,
                external_id=row.external_id,
                title=row.title,
                number=row.number,
                act_type=row.act_type,
                adopted_on=row.adopted_on,
                issuing_authority=row.issuing_authority,
                categories=tuple(row.categories or ()),
                legal_status=row.legal_status,
            )
            for row in rows
        ]

    def list_watched_acts(self) -> list[LegalAct]:
        query = select(LegalActRow).join(WatchlistRow).where(WatchlistRow.enabled.is_(True))
        return [
            LegalAct(
                id=row.id,
                external_id=row.external_id,
                title=row.title,
                number=row.number,
                act_type=row.act_type,
                adopted_on=row.adopted_on,
                issuing_authority=row.issuing_authority,
                categories=tuple(row.categories or ()),
                legal_status=row.legal_status,
            )
            for row in self.session.scalars(query)
        ]

    def last_coverage_through(self, source_name: str) -> date | None:
        return self.session.scalar(
            select(SourceCheckRow.coverage_through)
            .where(
                SourceCheckRow.source_name == source_name,
                SourceCheckRow.coverage_state == "source_reported_complete",
                SourceCheckRow.coverage_through.is_not(None),
            )
            .order_by(SourceCheckRow.coverage_through.desc())
            .limit(1)
        )

    def list_publication_external_ids(self, source_name: str) -> frozenset[str]:
        values = self.session.scalars(
            select(PublicationRow.external_id).where(
                PublicationRow.source_name == source_name,
                PublicationRow.external_id.is_not(None),
            )
        )
        return frozenset(value for value in values if value is not None)

    def add_watch(self, act_id) -> WatchEntry:
        existing = self.session.scalar(select(WatchlistRow).where(WatchlistRow.act_id == act_id))
        if existing:
            if not existing.enabled:
                existing.enabled = True
                self.session.flush()
            return WatchEntry(id=existing.id, act_id=existing.act_id, enabled=existing.enabled)
        row = WatchlistRow(id=uuid4(), act_id=act_id, enabled=True)
        self.session.add(row)
        self.session.flush()
        return WatchEntry(id=row.id, act_id=row.act_id)

    def has_publication(self, source_name: str, dedup_key: str) -> bool:
        return (
            self.session.scalar(
                select(PublicationRow.id).where(
                    PublicationRow.source_name == source_name,
                    PublicationRow.dedup_key == dedup_key,
                )
            )
            is not None
        )

    def add_publication(self, publication: dict) -> UUID:
        row = PublicationRow(id=uuid4(), **publication)
        self.session.add(row)
        self.session.flush()
        return row.id

    def add_check(self, check: SourceCheck) -> None:
        self.session.add(
            SourceCheckRow(
                id=check.id,
                source_name=check.source_name,
                status=check.status.value,
                started_at=check.started_at,
                finished_at=check.finished_at,
                publication_count=check.publication_count,
                error_code=check.error_code,
                error_message=check.error_message,
                coverage_start=check.coverage_start,
                coverage_through=check.coverage_through,
                coverage_state=check.coverage_state,
                coverage_message=check.coverage_message,
                requested_from=check.requested_from,
                requested_through=check.requested_through,
                processed_through=check.processed_through,
            )
        )
        self.session.flush()

    def update_check(self, check: SourceCheck) -> None:
        row = self.session.get(SourceCheckRow, check.id)
        if row is None:
            raise LookupError(f"Source check {check.id} does not exist")
        row.status = check.status.value
        row.started_at = check.started_at
        row.finished_at = check.finished_at
        row.publication_count = check.publication_count
        row.error_code = check.error_code
        row.error_message = check.error_message
        row.coverage_start = check.coverage_start
        row.coverage_through = check.coverage_through
        row.coverage_state = check.coverage_state
        row.coverage_message = check.coverage_message
        row.requested_from = check.requested_from
        row.requested_through = check.requested_through
        row.processed_through = check.processed_through
        self.session.flush()
