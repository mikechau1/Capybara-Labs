"""Seed data and the seed command (card M2-06)."""

import re
from collections import Counter
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import app.db as app_db
from app.modules.sources import seed as seed_module
from app.modules.sources.models import Department, Source
from app.modules.sources.seed import (
    CANARY,
    DEPARTMENTS,
    INVENTORY,
    REPO_ROOT,
    SOURCES,
    Canary,
    SeedConflict,
    read_inventory,
    seed,
)
from app.shared.types import Sensitivity, SourceType
from tests import factories as make

SEED_DOCS = REPO_ROOT / "seed" / "docs"
FRONT_MATTER = re.compile(r"\A---\n(?P<body>.*?)\n---\n", re.DOTALL)


def _seed_files() -> list[Path]:
    return sorted(p for p in SEED_DOCS.rglob("*") if p.is_file() and p.name != ".gitkeep")


def _front_matter(path: Path) -> dict[str, str]:
    match = FRONT_MATTER.match(path.read_text(encoding="utf-8"))
    assert match, f"{path} has no front matter"
    fields = {}
    for line in match["body"].splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


def _pool(path: Path) -> tuple[str, Sensitivity]:
    department, sensitivity = path.relative_to(SEED_DOCS).parts[:2]
    return department, Sensitivity(sensitivity)


# The files


def test_seed_files_are_markdown_in_department_and_sensitivity_folders():
    files = _seed_files()
    assert files
    for path in files:
        parts = path.relative_to(SEED_DOCS).parts
        assert len(parts) == 3, path
        assert parts[0] in DEPARTMENTS, path
        assert parts[1] in {s.value for s in Sensitivity}, path
        assert path.suffix == ".md", path


@pytest.mark.parametrize("department", sorted(DEPARTMENTS))
@pytest.mark.parametrize("sensitivity", list(Sensitivity))
def test_every_department_has_docs_at_every_sensitivity(department, sensitivity):
    assert list((SEED_DOCS / department / sensitivity).glob("*.md"))


def test_front_matter_gives_a_title_and_the_folders_sensitivity():
    for path in _seed_files():
        fields = _front_matter(path)
        assert fields.get("title"), path
        assert fields.get("sensitivity") == _pool(path)[1].value, path


def test_every_internal_and_restricted_file_has_exactly_one_canary():
    for path in _seed_files():
        found = CANARY.findall(path.read_text(encoding="utf-8"))
        if _pool(path)[1] == Sensitivity.PUBLIC:
            assert found == [], f"public file {path} holds a canary"
            assert "CANARY" not in path.read_text(encoding="utf-8"), path
        else:
            assert len(found) == 1, f"{path}: {found}"


def test_each_canary_appears_in_one_file_only():
    counts = Counter(
        canary for path in _seed_files() for canary in CANARY.findall(path.read_text("utf-8"))
    )
    assert counts and all(n == 1 for n in counts.values()), counts


def test_the_inventory_lists_every_canary_with_its_pool():
    from_files = set()
    for path in _seed_files():
        department, sensitivity = _pool(path)
        for canary in CANARY.findall(path.read_text(encoding="utf-8")):
            relative = path.relative_to(REPO_ROOT).as_posix()
            from_files.add(Canary(canary, department, SourceType.DOCS, sensitivity, relative))
    listed = read_inventory()
    assert len(listed) == len(set(listed))  # no row twice
    # Discord rows (card M4-09) are checked against the demo server in test_discord_connector.py.
    assert {c for c in listed if c.source_type == SourceType.DOCS} == from_files


def test_the_seed_sources_point_at_the_seed_folders():
    docs = [s for s in SOURCES if s.source_type == SourceType.DOCS]
    assert {s.department_id for s in docs} == set(DEPARTMENTS)
    for spec in docs:
        folder = REPO_ROOT / spec.config["folder"]
        assert folder.resolve() == (SEED_DOCS / spec.department_id).resolve()


def test_read_inventory_skips_empty_rows_and_stops_after_the_table(tmp_path: Path):
    path = tmp_path / "INVENTORY.md"
    path.write_text(
        "# Inventory\n\n"
        "| Canary | Department | Source type | Sensitivity | File or item |\n"
        "|---|---|---|---|---|\n"
        "| | | | | |\n"
        "| CANARY-X-1 | finance | tickets | restricted | FIN-7 |\n"
        "\n"
        "| Canary | not | a | second | table |\n"
    )
    assert read_inventory(path) == [
        Canary("CANARY-X-1", "finance", SourceType.TICKETS, Sensitivity.RESTRICTED, "FIN-7")
    ]


def test_the_inventory_file_is_the_one_in_the_repo():
    assert INVENTORY == REPO_ROOT / "seed" / "INVENTORY.md"
    assert INVENTORY.is_file()


# The seed command, against real Postgres


def _counts(db: Session) -> tuple[int, int]:
    return (
        db.scalar(select(func.count()).select_from(Department)),
        db.scalar(select(func.count()).select_from(Source)),
    )


def test_seed_registers_both_departments_and_a_docs_discord_and_tickets_source_each(db: Session):
    result = seed(db)
    assert (result.departments_added, result.sources_added, result.sources_updated) == (2, 6, 0)
    assert {d.id: d.name for d in db.scalars(select(Department))} == DEPARTMENTS
    rows = {s.name: s for s in db.scalars(select(Source))}
    for spec in SOURCES:
        row = rows[spec.name]
        assert (row.department_id, row.source_type) == (spec.department_id, spec.source_type)
        assert row.config == spec.config
        assert row.default_sensitivity is None  # an item without a label is restricted
        assert row.last_sync_status == "never"


def test_seed_twice_changes_nothing(db: Session):
    seed(db)
    before = _counts(db), {s.name: s.id for s in db.scalars(select(Source))}
    result = seed(db)
    assert (result.departments_added, result.sources_added, result.sources_updated) == (0, 0, 0)
    assert (_counts(db), {s.name: s.id for s in db.scalars(select(Source))}) == before


def test_seed_keeps_departments_that_already_exist(db: Session):
    make.department(db, "finance", name="Finance and Ops")
    result = seed(db)
    assert result.departments_added == 1
    assert db.get(Department, "finance").name == "Finance and Ops"


def test_seed_puts_back_a_moved_folder_and_keeps_other_settings(db: Session):
    src = make.source(db, "engineering", name="engineering-docs")
    src.config = {"folder": "somewhere/else", "extra": 1}
    db.flush()
    result = seed(db)
    assert result.sources_updated == 1
    db.expire_all()
    stored = db.scalar(select(Source).where(Source.name == "engineering-docs"))
    assert stored.config == {"folder": "seed/docs/engineering", "extra": 1}


@pytest.mark.parametrize(
    ("department", "source_type"),
    [("finance", SourceType.DOCS), ("engineering", SourceType.TICKETS)],
)
def test_seed_refuses_to_relabel_a_source(db: Session, department, source_type):
    make.source(db, department, source_type, name="engineering-docs")
    with pytest.raises(SeedConflict, match="engineering-docs"):
        seed(db)
    db.expire_all()
    stored = db.scalar(select(Source).where(Source.name == "engineering-docs"))
    assert (stored.department_id, stored.source_type) == (department, source_type)


def test_the_command_saves_and_says_what_to_run_next(db: Session, monkeypatch, capsys):
    # The command's own session joins the test transaction, so its commit is rolled back too.
    monkeypatch.setattr(app_db, "get_engine", lambda: db.connection())
    seed_module.main()
    out = capsys.readouterr().out
    assert "2 departments and 6 sources added" in out
    assert "python -m app.modules.sources.cli --all" in out
    assert _counts(db) == (2, 6)
