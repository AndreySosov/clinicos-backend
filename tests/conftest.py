from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from clinicos.regulations.infrastructure.models import Base
from clinicos.regulations.infrastructure.repositories import SqlRegulationsRepository
from clinicos.regulations.infrastructure.storage import FileArtifactStore


@pytest.fixture
def runtime(tmp_path: Path):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = Session(engine)
    yield session, SqlRegulationsRepository(session), FileArtifactStore(tmp_path / "artifacts")
    session.close()
    engine.dispose()
