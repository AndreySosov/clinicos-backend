from __future__ import annotations

import argparse
import getpass
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.authentication import create_password_hash
from config import get_settings, load_environment
from regulations.application import check_source, create_watch
from regulations.clinic_workflow import prepare_proposals_after_source_analysis
from regulations.infrastructure.document_processing import (
    process_candidate_document,
)
from regulations.infrastructure.legal_import import (
    import_catalog,
    load_catalog,
)
from regulations.infrastructure.legal_import import (
    preview as preview_catalog,
)
from regulations.infrastructure.models import (
    LegalActRow,
    OrganizationRow,
    PublicationRow,
    UserRow,
)
from regulations.infrastructure.repositories import (
    SourceCheckAlreadyRunning,
    SqlRegulationsRepository,
    source_check_connection,
)
from regulations.infrastructure.source_fixture import JsonFixtureSource
from regulations.infrastructure.source_pravo import PravoPublicationSource
from regulations.infrastructure.storage import FileArtifactStore


def _database_url() -> str:
    return get_settings().database_url


def _engine():
    return create_engine(_database_url())


def _data_dir() -> Path:
    return get_settings().data_dir


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="clinicos")
    commands = parser.add_subparsers(dest="area", required=True)
    db = commands.add_parser("db")
    db_commands = db.add_subparsers(dest="db_command", required=True)
    db_commands.add_parser("upgrade")
    regulations = commands.add_parser("regulations")
    regs = regulations.add_subparsers(dest="regulations_command", required=True)
    watch = regs.add_parser("watch")
    watch_commands = watch.add_subparsers(dest="watch_command", required=True)
    add = watch_commands.add_parser("add")
    add.add_argument("--external-id", required=True)
    add.add_argument("--title", required=True)
    check = regs.add_parser("check")
    check.add_argument("--source", choices=["fixture", "pravo"], required=True)
    check.add_argument("--from-date", type=date.fromisoformat)
    check.add_argument("--through-date", type=date.fromisoformat)
    regs.add_parser("list")
    review = regs.add_parser("review")
    review.add_argument("--retry", action="store_true")
    legal_import = regs.add_parser("import")
    legal_import.add_argument("--act-id")
    legal_import.add_argument("--category")
    legal_import.add_argument("--dry-run", action="store_true")
    legal_import.add_argument("--report", type=Path)
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    demo = commands.add_parser("demo")
    demo_commands = demo.add_subparsers(dest="demo_command", required=True)
    demo_commands.add_parser("seed")
    auth = commands.add_parser("auth")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    owner = auth_commands.add_parser("create-owner")
    owner.add_argument("--organization-name", required=True)
    owner.add_argument("--email", required=True)
    auth_commands.add_parser("seed-demo-users")
    return parser


def main(argv: list[str] | None = None) -> int:
    load_environment()
    args = _parser().parse_args(argv)
    if args.area == "db":
        config = Config("alembic.ini")
        config.set_main_option("sqlalchemy.url", _database_url().replace("%", "%%"))
        command.upgrade(config, "head")
        return 0

    engine = _engine()
    try:
        if args.area == "serve":
            from main import serve

            return serve(engine, host=args.host, port=args.port)
        if args.area == "demo":
            from regulations.clinic_workflow import seed_demo_data

            with Session(engine) as session:
                act, document = seed_demo_data(
                    session, FileArtifactStore(_data_dir() / "artifacts")
                )
                session.commit()
                print(f"demo_data_ready act={act.external_id} document={document.external_key}")
            return 0
        if args.area == "auth" and args.auth_command == "create-owner":
            email = args.email.strip().casefold()
            if "@" not in email or len(email) > 320:
                raise ValueError("Укажите корректный email")
            password = getpass.getpass("Новый пароль (не менее 12 символов): ")
            confirmation = getpass.getpass("Повторите пароль: ")
            if password != confirmation:
                raise ValueError("Пароли не совпадают")
            password_digest = create_password_hash(password)
            with Session(engine) as session:
                organization_name = args.organization_name.strip()
                if not organization_name:
                    raise ValueError("Укажите название организации")
                organization = session.scalar(
                    select(OrganizationRow).where(OrganizationRow.name == organization_name)
                )
                if organization is None:
                    organization = OrganizationRow(
                        id=uuid4(),
                        name=organization_name,
                        created_at=datetime.now(UTC),
                    )
                    session.add(organization)
                    session.flush()
                if session.scalar(select(UserRow.id).where(UserRow.email == email)) is not None:
                    raise ValueError("Пользователь с таким email уже существует")
                session.add(
                    UserRow(
                        id=uuid4(),
                        organization_id=organization.id,
                        email=email,
                        password_hash=password_digest,
                        is_active=True,
                        created_at=datetime.now(UTC),
                    )
                )
                session.commit()
                print(f"owner_created email={email} organization={organization.name}")
            return 0
        if args.area == "auth" and args.auth_command == "seed-demo-users":
            demo_users = ("larisa@demo.clinicos.local", "andrey@demo.clinicos.local")
            password = get_settings().demo_password
            if len(password) < 12:
                raise ValueError(
                    "Укажите CLINICOS_DEMO_PASSWORD длиной не менее 12 символов"
                )
            with Session(engine) as session:
                organization = session.scalar(
                    select(OrganizationRow).where(OrganizationRow.name == "ClinicOS Demo")
                )
                if organization is None:
                    organization = OrganizationRow(
                        id=uuid4(),
                        name="ClinicOS Demo",
                        created_at=datetime.now(UTC),
                    )
                    session.add(organization)
                    session.flush()
                for email in demo_users:
                    user = session.scalar(select(UserRow).where(UserRow.email == email))
                    if user is not None:
                        if user.organization_id != organization.id:
                            raise ValueError(
                                f"Демо-пользователь {email} принадлежит другой организации"
                            )
                        user.password_hash = create_password_hash(password)
                    else:
                        session.add(
                            UserRow(
                                id=uuid4(),
                                organization_id=organization.id,
                                email=email,
                                password_hash=create_password_hash(password),
                                is_active=True,
                                created_at=datetime.now(UTC),
                            )
                        )
                session.commit()
                print(f"demo_users_organization={organization.name}")
                for email in demo_users:
                    print(f"login={email} password=configured_CLINICOS_DEMO_PASSWORD")
            return 0
        if args.area == "regulations" and args.regulations_command == "import":
            catalog = load_catalog(Path(__file__).parent / "regulations" / "legal_act_catalog.json")
            selected = preview_catalog(catalog, act_id=args.act_id, category=args.category)
            if args.dry_run:
                result = {
                    "dry_run": True,
                    "selected": len(selected),
                    "acts": [
                        {
                            "id": item["id"],
                            "title": item["official_title"],
                            "categories": item["categories"],
                            "source_url": item.get("source_url"),
                            "validation_status": item.get("verification_status", "unverified"),
                        }
                        for item in selected
                    ],
                }
            else:
                with Session(engine) as session:
                    result = import_catalog(
                        session,
                        catalog,
                        FileArtifactStore(_data_dir() / "artifacts"),
                        act_id=args.act_id,
                        category=args.category,
                    )
            rendered = json.dumps(result, ensure_ascii=False, indent=2)
            print(rendered)
            if args.report:
                args.report.parent.mkdir(parents=True, exist_ok=True)
                args.report.write_text(rendered + "\n", encoding="utf-8")
            return 1 if result.get("errors") else 0

        with Session(engine) as session:
            repo = SqlRegulationsRepository(session)
            if args.regulations_command == "watch":
                act = repo.find_act_by_external_id(args.external_id)
                if act is None:
                    act = repo.add_act(args.external_id, args.title)
                entry = create_watch(repo, act.id)
                session.commit()
                print(f"watching act={act.external_id} watch_id={entry.id}")
                return 0
            if args.regulations_command == "check":
                source = (
                    PravoPublicationSource()
                    if args.source == "pravo"
                    else JsonFixtureSource(get_settings().fixture_file)
                )
                try:
                    with source_check_connection(engine, source.name):
                        artifact_store = FileArtifactStore(_data_dir() / "artifacts")

                        def prepare_linked_documents(publication_id: UUID) -> None:
                            publication = session.get(PublicationRow, publication_id)
                            if publication is not None:
                                prepare_proposals_after_source_analysis(
                                    session, publication, artifact_store
                                )

                        result = check_source(
                            repo,
                            source,
                            artifact_store,
                            from_date=args.from_date,
                            through_date=args.through_date,
                            candidate_processor=process_candidate_document,
                            publication_handler=prepare_linked_documents,
                        )
                        session.commit()
                except SourceCheckAlreadyRunning as exc:
                    print(str(exc), file=sys.stderr)
                    return 2
                print(
                    f"check={result.id} status={result.status} "
                    f"publications={result.publication_count} "
                    f"coverage={result.coverage_state} "
                    f"through={result.coverage_through or 'unknown'}"
                )
                if result.coverage_message:
                    print(result.coverage_message)
                if result.error_message:
                    print(result.error_message, file=sys.stderr)
                    return 1
                if result.status.value == "incomplete_coverage":
                    return 3
                return 0
            if args.regulations_command == "list":
                for act in session.scalars(select(LegalActRow).order_by(LegalActRow.title)):
                    print(f"act={act.external_id} title={act.title}")
                for publication in session.scalars(
                    select(PublicationRow).order_by(PublicationRow.detected_at)
                ):
                    print(
                        f"publication={publication.external_id or publication.dedup_key} "
                        f"kind={publication.kind} state={publication.processing_state} "
                        f"sha256={publication.artifact_sha256}"
                    )
                return 0
            if args.regulations_command == "review":
                rows = list(
                    session.scalars(
                        select(PublicationRow)
                        .where(PublicationRow.link_state == "needs_review")
                        .order_by(PublicationRow.detected_at)
                    )
                )
                if args.retry:
                    catalog_acts = repo.list_catalog_acts()
                    for publication in rows:
                        metadata = publication.source_metadata
                        if metadata.get("analysis_status") == "completed":
                            continue
                        metadata, processing_state = process_candidate_document(
                            path=Path(publication.artifact_path),
                            source_metadata=metadata,
                            watched_acts=catalog_acts,
                            publication_id=publication.external_id or "",
                            publication_url=publication.source_url or "",
                        )
                        publication.source_metadata = metadata
                        publication.processing_state = processing_state
                    session.commit()
                for publication in rows:
                    metadata = publication.source_metadata
                    print(
                        json.dumps(
                            {
                                "publication_id": publication.external_id,
                                "publication_title": metadata.get("official_title"),
                                "publication_url": publication.source_url,
                                "link_state": publication.link_state,
                                "processing_state": publication.processing_state,
                                "text_extraction": metadata.get("text_extraction"),
                                "detected_act_mentions": metadata.get("detected_act_mentions", []),
                                "analysis_status": metadata.get("analysis_status"),
                                "analysis_error": metadata.get("analysis_error"),
                                "change_analysis": metadata.get("change_analysis"),
                            },
                            ensure_ascii=False,
                            indent=2,
                            default=str,
                        )
                    )
                return 0
    finally:
        engine.dispose()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
