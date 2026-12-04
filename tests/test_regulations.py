import hashlib
import json
from pathlib import Path

from sqlalchemy import func, select

from clinicos.regulations.application import check_source, create_watch
from clinicos.regulations.domain import CheckStatus
from clinicos.regulations.infrastructure.models import PublicationRow, SourceCheckRow
from clinicos.regulations.infrastructure.source_fixture import JsonFixtureSource


def write_fixture(path: Path, publications: list[dict]) -> None:
    path.write_text(json.dumps({"publications": publications}), encoding="utf-8")


def item(
    source_id="pub-1", related=("LAW-1",), kind="amendment", text="original bytes", published=None
):
    return {
        "source_id": source_id,
        "kind": kind,
        "related_act_external_ids": list(related),
        "published_on": published,
        "effective_on": None,
        "text": text,
    }


def setup_watch(repo, *external_ids):
    for external_id in external_ids:
        act = repo.add_act(external_id, f"Act {external_id}")
        create_watch(repo, act.id)


def test_first_discovery_saves_publication_and_exact_artifact(runtime, tmp_path):
    session, repo, store = runtime
    setup_watch(repo, "LAW-1")
    fixture = tmp_path / "fixture.json"
    write_fixture(fixture, [item()])

    result = check_source(repo, JsonFixtureSource(fixture), store)
    session.commit()

    publication = session.scalar(select(PublicationRow))
    artifact = Path(publication.artifact_path)
    assert result.status == CheckStatus.PUBLICATIONS_FOUND
    assert publication.kind == "amendment"
    assert publication.link_state == "linked"
    assert publication.published_on is None
    assert publication.effective_on is None
    assert publication.artifact_sha256 == hashlib.sha256(b"original bytes").hexdigest()
    assert artifact.read_bytes() == b"original bytes"
    assert publication.processing_state == "stored"


def test_second_check_is_no_change_and_repeat_publication_is_deduplicated(runtime, tmp_path):
    session, repo, store = runtime
    setup_watch(repo, "LAW-1")
    fixture = tmp_path / "fixture.json"
    write_fixture(fixture, [item()])
    source = JsonFixtureSource(fixture)
    first = check_source(repo, source, store)
    session.commit()
    second = check_source(repo, source, store)
    session.commit()

    assert first.status == CheckStatus.PUBLICATIONS_FOUND
    assert second.status == CheckStatus.CHECKED_NO_CHANGES
    assert session.scalar(select(func.count()).select_from(PublicationRow)) == 1
    assert session.scalar(select(func.count()).select_from(SourceCheckRow)) == 2


def test_ambiguous_act_link_is_review_and_publication_kinds_are_distinct(runtime, tmp_path):
    session, repo, store = runtime
    setup_watch(repo, "LAW-A", "LAW-B")
    fixture = tmp_path / "fixture.json"
    write_fixture(
        fixture,
        [
            item("amendment", ("LAW-A",), "amendment"),
            item("edition", ("LAW-B",), "consolidated_edition"),
            item("ambiguous", ("LAW-A", "LAW-B"), "other"),
        ],
    )

    result = check_source(repo, JsonFixtureSource(fixture), store)
    session.commit()
    rows = list(session.scalars(select(PublicationRow).order_by(PublicationRow.external_id)))

    assert result.publication_count == 3
    assert {row.kind for row in rows} == {"amendment", "consolidated_edition", "other"}
    by_id = {row.external_id: row for row in rows}
    assert by_id["amendment"].link_state == "linked"
    assert by_id["edition"].link_state == "linked"
    assert by_id["ambiguous"].link_state == "needs_review"
    assert by_id["ambiguous"].affected_act_id is None
    assert by_id["ambiguous"].processing_state == "needs_review"


def test_unavailable_source_is_failed_not_no_changes(runtime, tmp_path):
    session, repo, store = runtime
    setup_watch(repo, "LAW-1")
    missing = JsonFixtureSource(tmp_path / "missing.json")

    result = check_source(repo, missing, store)
    session.commit()
    row = session.scalar(select(SourceCheckRow))

    assert result.status == CheckStatus.FAILED
    assert result.error_message
    assert row.status == "failed"
    assert row.error_code == "FileNotFoundError"


def test_artifact_store_never_overwrites_and_validates_checksum(runtime, tmp_path):
    _, _, store = runtime
    content = b"source original"
    import hashlib

    digest = hashlib.sha256(content).hexdigest()
    path = store.put(content, digest)
    assert store.put(content, digest) == path
    assert path.read_bytes() == content
    try:
        store.put(b"different", digest)
    except ValueError:
        pass
    else:
        raise AssertionError("checksum mismatch was accepted")
    assert path.read_bytes() == content


def test_check_records_actual_timestamps(runtime, tmp_path):
    session, repo, store = runtime
    setup_watch(repo, "LAW-1")
    fixture = tmp_path / "fixture.json"
    write_fixture(fixture, [])
    result = check_source(repo, JsonFixtureSource(fixture), store)
    session.commit()
    check = session.get(SourceCheckRow, result.id)
    assert check.started_at is not None
    assert check.finished_at is not None
    assert check.status == "checked_no_changes"
