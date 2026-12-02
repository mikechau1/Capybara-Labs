"""Return the demo to its starting state. Card M5-04 owns this file.

Run with the database owner's login, which only the `migrate` service has (card M3-07):

    docker compose run --rm migrate python -m app.modules.sources.reset --drop capybara

then load the company again, as on a new stack (card M2-06):

    docker compose run --rm api python -m app.modules.sources.seed
    docker compose run --rm api python -m app.modules.sources.cli --all

Why it recreates the whole database: grants and audit events refuse DELETE and TRUNCATE
(migrations 0003 and 0004). A grant is revoked, never deleted, and the audit log is
append-only. So reset doesn't empty tables. It drops the app's database and creates it again at
the latest migration, with every trigger, permission and row-level security policy back in
place. Nothing in it survives: conversations, grants, access requests, audit events,
department webhooks, sources, documents and chunks.

What it leaves alone:
- the mock ticketing system, a database of its own (card M4-07);
- Keycloak's users;
- the database logins, which belong to the server, not to one database.

A Discord source connected to a live server comes back reading the saved copy. Run `discord
connect` again after the seed (docs/discord-setup.md).

The running API and scheduler don't need a restart: the drop closes their connections
(`WITH (FORCE)`), and the app's engine checks a connection before it uses one
(`pool_pre_ping`, app/db.py).

Guards, all checked before anything is dropped:
- `--drop <name>` must name the database in MIGRATION_DATABASE_URL;
- never the server's own databases (`postgres`, `template0`, `template1`);
- the login must be able to create databases, and own this one or be a superuser. A login that
  could drop it but not create it again would lose the demo.
"""

import argparse
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, create_engine, make_url, text
from sqlalchemy.exc import OperationalError

from app.config import get_settings

API_ROOT = Path(__file__).resolve().parents[3]
SERVER_DATABASES = frozenset({"postgres", "template0", "template1"})


class ResetError(Exception):
    """Reset refused, or the database server couldn't be reached. Nothing was dropped."""


def _check_rights(conn: Connection, name: str) -> None:
    login, superuser, may_create = conn.execute(
        text("SELECT rolname, rolsuper, rolcreatedb FROM pg_roles WHERE rolname = current_user")
    ).one()
    if not (superuser or may_create):
        raise ResetError(
            f"The login {login!r} can't create databases, so dropping {name!r} would lose it. "
            "Reset with the database owner's login (MIGRATION_DATABASE_URL), e.g. through the "
            "migrate service; the API's own login is never enough."
        )
    owner = conn.scalar(
        text("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = :name"),
        {"name": name},
    )
    if owner is not None and owner != login and not superuser:
        raise ResetError(
            f"The database {name!r} belongs to {owner!r}, not to {login!r}. Reset with the "
            "owner's login (MIGRATION_DATABASE_URL)."
        )


def reset(owner_url: str, confirm: str) -> None:
    """Drop the database `owner_url` names and create it again at the latest migration.

    `confirm` must be that database's name. Raises ResetError, having dropped nothing, when a
    guard refuses or the server can't be reached."""
    url = make_url(owner_url)
    name = url.database
    if not name:
        raise ResetError("MIGRATION_DATABASE_URL names no database.")
    if name in SERVER_DATABASES:
        raise ResetError(f"{name!r} is one of the server's own databases; reset never drops it.")
    if confirm != name:
        raise ResetError(
            f"--drop {confirm!r} doesn't match the database in MIGRATION_DATABASE_URL "
            f"({name!r}). Nothing was changed."
        )

    server = create_engine(
        url.set(database="postgres"),
        isolation_level="AUTOCOMMIT",  # DROP and CREATE DATABASE can't run in a transaction
        connect_args={"connect_timeout": 10},
    )
    try:
        with server.connect() as conn:
            _check_rights(conn, name)
            quoted = conn.dialect.identifier_preparer.quote_identifier(name)
            conn.execute(text(f"DROP DATABASE IF EXISTS {quoted} WITH (FORCE)"))
            conn.execute(text(f"CREATE DATABASE {quoted}"))
    except OperationalError as exc:
        raise ResetError(f"Couldn't reach the database server: {exc.orig}") from exc
    finally:
        server.dispose()

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    config.attributes["database_url"] = owner_url
    command.upgrade(config, "head")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.modules.sources.reset",
        description="Return the demo to its starting state: drop the app's database and create "
        "it again, empty, at the latest migration.",
    )
    parser.add_argument(
        "--drop",
        required=True,
        metavar="DATABASE",
        help="the name of the database in MIGRATION_DATABASE_URL, typed out as a check",
    )
    args = parser.parse_args(argv)

    owner_url = get_settings().migration_database_url
    if not owner_url:
        print(
            "MIGRATION_DATABASE_URL is not set: reset runs as the database owner. Run it through "
            "the migrate service, which has it from .env.",
            file=sys.stderr,
        )
        return 1
    try:
        reset(owner_url, confirm=args.drop)
    except ResetError as exc:
        print(f"Reset refused: {exc}", file=sys.stderr)
        return 1
    print(
        f"Reset done: {args.drop!r} is empty, at the latest migration. Next: "
        "python -m app.modules.sources.seed, then python -m app.modules.sources.cli --all"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
