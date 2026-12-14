from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from regulations.domain import LegalAct, PublicationKind, SourceBatch, SourcePublication


class JsonFixtureSource:
    """Local JSON fixture adapter. It performs no network access."""

    name = "fixture"

    def __init__(self, path: Path):
        self.path = path

    def fetch_publications(
        self,
        since: date | None = None,
        *,
        from_date: date | None = None,
        through_date: date | None = None,
        watchlist: Sequence[LegalAct] = (),
        catalog_acts: Sequence[LegalAct] = (),
        known_external_ids: frozenset[str] = frozenset(),
    ) -> SourceBatch:
        del since, from_date, through_date, watchlist, catalog_acts, known_external_ids
        data: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
        result = []
        for item in data.get("publications", []):
            result.append(
                SourcePublication(
                    source_name=self.name,
                    external_id=item.get("source_id"),
                    kind=PublicationKind(item["kind"]),
                    source_url=item.get("source_url"),
                    published_on=_date(item.get("published_on")),
                    effective_on=_date(item.get("effective_on")),
                    related_act_external_ids=tuple(item.get("related_act_external_ids", [])),
                    source_metadata=item.get("source_metadata", {}),
                    payload=item["text"].encode("utf-8"),
                )
            )
        return SourceBatch(publications=tuple(result))


def _date(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None
