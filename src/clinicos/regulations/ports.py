from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Protocol
from uuid import UUID

from clinicos.regulations.domain import LegalAct, SourceBatch, SourceCheck, WatchEntry


class LegalSourcePort(Protocol):
    """Port implemented by a source adapter. No HTTP or vendor details leak into domain."""

    @property
    def name(self) -> str: ...

    def fetch_publications(
        self,
        since: date | None = None,
        *,
        from_date: date | None = None,
        through_date: date | None = None,
        watchlist: Sequence[LegalAct] = (),
        known_external_ids: frozenset[str] = frozenset(),
    ) -> SourceBatch: ...


class RegulationsRepository(Protocol):
    def add_act(self, external_id: str, title: str) -> LegalAct: ...
    def find_act_by_external_id(self, external_id: str) -> LegalAct | None: ...
    def list_watched_acts(self) -> list[LegalAct]: ...
    def last_coverage_through(self, source_name: str) -> date | None: ...
    def list_publication_external_ids(self, source_name: str) -> frozenset[str]: ...
    def add_watch(self, act_id: UUID) -> WatchEntry: ...
    def has_publication(self, source_name: str, dedup_key: str) -> bool: ...
    def add_publication(self, publication: dict) -> None: ...
    def add_check(self, check: SourceCheck) -> None: ...
