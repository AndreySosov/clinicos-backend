from __future__ import annotations

from collections.abc import Generator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from clinicos.config import get_settings
from clinicos.regulations.infrastructure.storage import FileArtifactStore


def get_session(request: Request) -> Generator[Session, None, None]:
    with Session(request.app.state.engine) as session:
        yield session


def get_artifact_store() -> FileArtifactStore:
    return FileArtifactStore(get_settings().data_dir / "artifacts")


SessionDep = Annotated[Session, Depends(get_session)]
ArtifactStoreDep = Annotated[FileArtifactStore, Depends(get_artifact_store)]
