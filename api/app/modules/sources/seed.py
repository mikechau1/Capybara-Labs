"""Seed data for the demo company. Card M2-06 owns this file.

Run with:   python -m app.modules.sources.seed
then:       python -m app.modules.sources.cli --all     (ingestion, cards M2-04 and M2-05)

`seed` registers the two departments and one docs source per department. It doesn't load the
documents: ingestion reads them from the folder each source points to, so seeded data goes
through the same path, and gets the same labels, as real data.

Safe to run again. It adds what is missing, fixes a seed source's folder, and changes
nothing else. A source with a seed name but another department or type is refused, never
relabelled: moving a source would move every document it already has.

Seed files (for the docs connector, card M2-05):
- `seed/docs/<department>/<sensitivity>/<name>.md`, each starting with front matter that
  gives `title:` and `sensitivity:`. The folder and the front matter always agree.
- Seed sources have no default sensitivity, so an item that arrives without one is treated
  as restricted.
- Every internal and restricted file holds exactly one canary (`CANARY-...`), listed in
  `seed/INVENTORY.md`; no public file holds one. `read_inventory()` parses that table for the
  leakage tests (card M2-08). `tests/test_seed.py` checks all of this.

Paths are relative to the repo root. The API image holds only `api/`, so ingestion in
Docker needs `seed/` mounted at the same relative place (cards M2-04 and M2-05).
"""

import re
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.sources.models import Department, Source
from app.shared.types import Sensitivity, SourceType

# api/app/modules/sources/seed.py -> the repo root.
REPO_ROOT = Path(__file__).resolve().parents[4]
INVENTORY = REPO_ROOT / "seed" / "INVENTORY.md"
CANARY = re.compile(r"\bCANARY-[A-Z0-9]+(?:-[A-Z0-9]+)+\b")

DEPARTMENTS = {"engineering": "Engineering", "finance": "Finance"}


@dataclass(frozen=True)
class SeedSource:
    name: str
    department_id: str
    source_type: SourceType
    folder: str  # relative to the repo root


SOURCES = [
    SeedSource("engineering-docs", "engineering", SourceType.DOCS, "seed/docs/engineering"),
    SeedSource("finance-docs", "finance", SourceType.DOCS, "seed/docs/finance"),
]


class SeedConflict(RuntimeError):
    """A seed source name is taken by a source with another department or type."""


@dataclass(frozen=True)
class SeedResult:
    departments_added: int
    sources_added: int
    sources_updated: int


def seed(db: Session) -> SeedResult:
    """Register the seed departments and sources. Flushes; the caller commits."""
    departments_added = 0
    for department_id, name in DEPARTMENTS.items():
        if db.get(Department, department_id) is None:
            db.add(Department(id=department_id, name=name))
            departments_added += 1
    db.flush()

    sources_added = sources_updated = 0
    for spec in SOURCES:
        row = db.scalar(select(Source).where(Source.name == spec.name))
        if row is None:
            db.add(
                Source(
                    name=spec.name,
                    department_id=spec.department_id,
                    source_type=spec.source_type,
                    default_sensitivity=None,
                    config={"folder": spec.folder},
                )
            )
            sources_added += 1
        elif (row.department_id, row.source_type) != (spec.department_id, spec.source_type):
            raise SeedConflict(
                f"source {spec.name!r} exists as {row.department_id}/{row.source_type}, "
                f"not {spec.department_id}/{spec.source_type}; rename or remove it first"
            )
        elif row.config.get("folder") != spec.folder:
            row.config["folder"] = spec.folder
            sources_updated += 1
    db.flush()
    return SeedResult(departments_added, sources_added, sources_updated)


@dataclass(frozen=True)
class Canary:
    canary: str
    department: str
    source_type: SourceType
    sensitivity: Sensitivity
    file: str  # relative to the repo root, or the item's ID for tickets and Discord


def read_inventory(path: Path = INVENTORY) -> list[Canary]:
    """The rows of the canary table in seed/INVENTORY.md."""
    rows: list[Canary] = []
    in_table = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("| Canary |"):
            in_table = True
            continue
        if not in_table:
            continue
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if all(set(cell) <= set("-: ") for cell in cells):  # the |---| row, or an empty row
            continue
        canary, department, source_type, sensitivity, file = cells
        rows.append(
            Canary(canary, department, SourceType(source_type), Sensitivity(sensitivity), file)
        )
    return rows


def main() -> None:
    from app.db import get_engine

    with Session(get_engine()) as db:
        result = seed(db)
        db.commit()
    print(
        f"Seed done: {result.departments_added} departments and {result.sources_added} "
        f"sources added, {result.sources_updated} sources updated. "
        "Next: python -m app.modules.sources.cli --all"
    )


if __name__ == "__main__":
    main()
