import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from regulations.infrastructure.models import Base
from regulations.infrastructure.repositories import SqlRegulationsRepository
from regulations.infrastructure.storage import FileArtifactStore


@pytest.fixture
def runtime(tmp_path: Path):
    database_url = os.environ.get("CLINICOS_TEST_DATABASE_URL")
    use_postgres = (
        os.environ.get("CLINICOS_RUN_POSTGRES_TESTS") == "1"
        and database_url is not None
    )
    engine = create_engine(database_url if use_postgres else "sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = Session(engine)
    yield session, SqlRegulationsRepository(session), FileArtifactStore(tmp_path / "artifacts")
    session.close()
    engine.dispose()
