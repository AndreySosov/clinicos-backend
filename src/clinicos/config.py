from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    data_dir: Path
    fixture_file: Path
    llm_api_key: str = field(repr=False)
    llm_base_url: str
    llm_model: str = field(repr=False)
    pdftotext: str | None
    pdftoppm: str | None
    tesseract: str | None
    tessdata_dir: Path | None

    @classmethod
    def from_environment(cls, environment: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environment is None else environment
        return cls(
            database_url=env.get(
                "DATABASE_URL",
                "postgresql+psycopg://clinicos:clinicos@localhost:5432/clinicos",
            ),
            data_dir=Path(env.get("CLINICOS_DATA_DIR", "./data")),
            fixture_file=Path(env.get("CLINICOS_FIXTURE_FILE", "data/fixtures/publications.json")),
            llm_api_key=_first_value(env, "ROUTERAI_API_KEY", "LLM_API_KEY"),
            llm_base_url=(
                _first_value(env, "ROUTERAI_BASE_URL", "LLM_BASE_URL")
                or "https://routerai.ru/api/v1"
            ).rstrip("/"),
            llm_model=_first_value(env, "ROUTERAI_MODEL", "LLM_MODEL"),
            pdftotext=_optional_value(env, "CLINICOS_PDFTOTEXT"),
            pdftoppm=_optional_value(env, "CLINICOS_PDFTOPPM"),
            tesseract=_optional_value(env, "CLINICOS_TESSERACT"),
            tessdata_dir=_optional_path(env, "CLINICOS_TESSDATA_DIR"),
        )


def get_settings() -> Settings:
    """Read current process settings; resolves environment in exactly one module."""
    return Settings.from_environment()


def load_environment() -> None:
    """Load the root .env file without replacing values explicitly set by the process."""
    load_dotenv(override=False)


def _first_value(env: Mapping[str, str], *names: str) -> str:
    for name in names:
        value = _optional_value(env, name)
        if value:
            return value
    return ""


def _optional_value(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name, "").strip()
    return value or None


def _optional_path(env: Mapping[str, str], name: str) -> Path | None:
    value = _optional_value(env, name)
    return Path(value) if value else None
