"""Seed data for the demo company. Card M2-06 owns this file.

Run with:   python -m app.modules.sources.seed
then:       python -m app.modules.sources.cli --all     (ingestion, cards M2-04 and M2-05)

`seed` registers the two departments, and per department one docs source, one Discord source
and one tickets source. It doesn't load the documents: ingestion reads them from where each
source points, so seeded data goes through the same path, and gets the same labels, as real
data.

Safe to run again. It adds what is missing, puts back a seed source's settings (its folder, or
its Discord channels), and changes nothing else. A source with a seed name but another
department or type is refused, never relabelled: moving a source would move every document it
already has. A Discord seed source connected to a live server (`discord connect`, which drops
its "replay") is left alone: its channel IDs are the live server's, not the saved copy's.

Seed files (for the docs connector, card M2-05):
- `seed/docs/<department>/<sensitivity>/<name>.md`, each starting with front matter that
  gives `title:` and `sensitivity:`. The folder and the front matter always agree.
- Seed sources have no default sensitivity, so an item that arrives without one is treated
  as restricted.
- Every internal and restricted file holds exactly one canary (`CANARY-...`), listed in
  `seed/INVENTORY.md`; no public file holds one. `read_inventory()` parses that table for the
  leakage tests (card M2-08). `tests/test_seed.py` checks all of this.

Discord seed sources (card M4-09) replay `seed/discord/demo-server.json`, a saved copy of the
demo server, so the demo needs no bot token. `DISCORD_CHANNELS` says which channels each
department's source reads, by name; their IDs come from that file. Their canaries are listed in
`seed/INVENTORY.md` too, with the item's document ID. See docs/discord-setup.md.

Tickets seed sources (card M4-07) read the mock ticketing system, a database of its own loaded
from `seed/tickets/` (see the README there), each its own team's tickets. Their canaries are
listed in `seed/INVENTORY.md` with the ticket's ID.

Paths are relative to the repo root. The API image holds only `api/`, so ingestion in
Docker needs `seed/` mounted at the same relative place (cards M2-04 and M2-05).
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.sources.connectors.discord_snapshot import (
    ANNOUNCEMENT,
    FORUM,
    TEXT,
    load_snapshot,
)
from app.modules.sources.models import Department, Source
from app.shared.types import Sensitivity, SourceType

# api/app/modules/sources/seed.py -> the repo root.
REPO_ROOT = Path(__file__).resolve().parents[4]
INVENTORY = REPO_ROOT / "seed" / "INVENTORY.md"
CANARY = re.compile(r"\bCANARY-[A-Z0-9]+(?:-[A-Z0-9]+)+\b")

DEPARTMENTS = {"engineering": "Engineering", "finance": "Finance"}


DEMO_DISCORD = "seed/discord/demo-server.json"
# The demo server's channels each department's Discord source reads, and their sensitivity.
# Any other channel (#random, #access-approvals) is read by no source.
DISCORD_CHANNELS = {
    "engineering": {
        "eng-general": Sensitivity.PUBLIC,
        "eng-payments": Sensitivity.INTERNAL,
        "eng-incidents": Sensitivity.RESTRICTED,
    },
    "finance": {
        "fin-announcements": Sensitivity.PUBLIC,
        "fin-ap-team": Sensitivity.INTERNAL,
        "fin-leadership": Sensitivity.RESTRICTED,
    },
}


@dataclass(frozen=True)
class SeedSource:
    name: str
    department_id: str
    source_type: SourceType
    config: dict[str, Any] = field(hash=False)  # folder paths are relative to the repo root


def _docs_source(department_id: str) -> SeedSource:
    return SeedSource(
        f"{department_id}-docs",
        department_id,
        SourceType.DOCS,
        {"folder": f"seed/docs/{department_id}"},
    )


def _discord_source(department_id: str) -> SeedSource:
    snapshot = load_snapshot(REPO_ROOT / DEMO_DISCORD)
    ids = {
        c["name"]: c["id"]
        for c in snapshot.channels.values()
        if c["type"] in (TEXT, ANNOUNCEMENT, FORUM)
    }
    channels = {
        ids[name]: {"sensitivity": label.value}
        for name, label in DISCORD_CHANNELS[department_id].items()
    }
    return SeedSource(
        f"{department_id}-discord",
        department_id,
        SourceType.DISCORD,
        {"guild_id": snapshot.guild["id"], "channels": channels, "replay": DEMO_DISCORD},
    )


def _tickets_source(department_id: str) -> SeedSource:
    # The mock ticket system's team names match the department ids (seed/tickets/tickets.sql).
    return SeedSource(
        f"{department_id}-tickets",
        department_id,
        SourceType.TICKETS,
        {"department": department_id},
    )


SOURCES = [
    _docs_source("engineering"),
    _docs_source("finance"),
    _discord_source("engineering"),
    _discord_source("finance"),
    _tickets_source("engineering"),
    _tickets_source("finance"),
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
                    config=dict(spec.config),
                )
            )
            sources_added += 1
        elif (row.department_id, row.source_type) != (spec.department_id, spec.source_type):
            raise SeedConflict(
                f"source {spec.name!r} exists as {row.department_id}/{row.source_type}, "
                f"not {spec.department_id}/{spec.source_type}; rename or remove it first"
            )
        elif spec.source_type == SourceType.DISCORD and "replay" not in row.config:
            continue  # connected to a live server (`discord connect`): its channels are its own
        else:
            stale = {k: v for k, v in spec.config.items() if row.config.get(k) != v}
            for key, value in stale.items():
                row.config[key] = value  # whole values: MutableDict sees top-level assignments
            sources_updated += bool(stale)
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
