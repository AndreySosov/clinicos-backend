from __future__ import annotations

from uuid import UUID, uuid5

_IMPACT_RESULT_NAMESPACE = UUID("b5a0ad12-d2b9-4c7b-8a55-6b69b79ac213")


def impact_result_id(publication_id: UUID, document_id: UUID, version_id: UUID) -> UUID:
    """Stable identifier for a persisted publication/document/version impact result."""
    return uuid5(
        _IMPACT_RESULT_NAMESPACE,
        f"{publication_id}:{document_id}:{version_id}",
    )
