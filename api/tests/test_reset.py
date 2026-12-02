"""The demo reset (card M5-04): the app's database comes back empty at the latest migration, and
nothing is dropped unless the owner's login names the database it means.

Each test gets a database of its own on the test server, filled with one grant and one audit
event: the two kinds of row that refuse DELETE and TRUNCATE, which is why reset recreates the
database instead of emptying tables.
"""

from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import URL, Engine, create_engine, make_url, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import Settings
from app.modules.audit.schemas import AuditEventCreate
from app.modules.audit.writer import record
from app.modules.sources import reset as reset_module
from app.modules.sources.reset import ResetError, reset
from tests import factories
from tests.conftest import API_ROOT, _skip_or_fail, _TestDatabaseSettings

PROBE = "capybara_reset_probe"  # a login of the test's own, without the owner's rights


def _alembic(url: URL) -> Config:
    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    config.attributes["database_url"] = url.render_as_string(hide_password=False)
    config.attributes["keep_logging"] = True
    return config


@pytest.fixture
def server() -> Iterator[Engine]:
    url = make_url(_TestDatabaseSettings().url())
    engine = create_engine(
        url.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": 3},
    )
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except OperationalError as exc:
        engine.dispose()
        _skip_or_fail(f"No test database server: {exc.orig}")
    yield engine
    engine.dispose()


@pytest.fixture
def demo(server: Engine) -> Iterator[URL]:
    """A demo database at the latest migration, holding one grant and one audit event."""
    url = make_url(_TestDatabaseSettings().url())
    name = f"{url.database}_reset_test"
    with server.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    demo_url = url.set(database=name)
    command.upgrade(_alembic(demo_url), "head")
    engine = create_engine(demo_url)
    with Session(engine) as db:
        factories.grant(db, "finance")
        record(
            db,
            AuditEventCreate(
                type="grant_created",
                user_id="fin.owner",
                user_department="finance",
                user_role="owner",
            ),
        )
        db.commit()
    engine.dispose()
    try:
        yield demo_url
    finally:
        with server.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


@pytest.fixture
def probe(server: Engine, demo: URL) -> Iterator[URL]:
    """The demo database's URL under a login that may connect but not create databases, like
    the API's own login."""
    with server.connect() as conn:
        conn.execute(text(f'DROP ROLE IF EXISTS "{PROBE}"'))
        conn.execute(text(f"CREATE ROLE \"{PROBE}\" LOGIN PASSWORD 'probe' NOCREATEDB"))
    try:
        yield demo.set(username=PROBE, password="probe")
    finally:
        with server.connect() as conn:
            # A test may have handed it the demo database; give it back before dropping it.
            conn.execute(text(f'ALTER DATABASE "{demo.database}" OWNER TO CURRENT_USER'))
            conn.execute(text(f'DROP ROLE IF EXISTS "{PROBE}"'))


def _counts(url: URL) -> dict[str, int]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return {
                table: conn.scalar(text(f"SELECT count(*) FROM {table}"))
                for table in ("grants", "audit_events", "departments")
            }
    finally:
        engine.dispose()


def _url(url: URL) -> str:
    return url.render_as_string(hide_password=False)


def _as_owner(url: URL) -> URL:
    owner = make_url(_TestDatabaseSettings().url())
    return url.set(username=owner.username, password=owner.password)


UNTOUCHED = {"grants": 1, "audit_events": 1, "departments": 1}


def test_reset_empties_the_demo_and_keeps_its_rules(demo):
    assert _counts(demo) == UNTOUCHED

    reset(_url(demo), confirm=demo.database)

    assert _counts(demo) == {"grants": 0, "audit_events": 0, "departments": 0}
    engine = create_engine(demo)
    try:
        with engine.connect() as conn:
            head = ScriptDirectory.from_config(_alembic(demo)).get_current_head()
            assert MigrationContext.configure(conn).get_current_revision() == head
            # The rules the migrations set come back with the tables: the audit log is still
            # append-only and chunks are still filtered by the database.
            triggers = conn.scalars(text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal"))
            assert {"audit_events_no_update_or_delete", "audit_events_no_truncate"} <= set(triggers)
            assert conn.scalar(text("SELECT relrowsecurity FROM pg_class WHERE relname = 'chunks'"))
    finally:
        engine.dispose()


def test_connections_open_before_the_reset_work_after_it(demo):
    """The API and the scheduler keep pooled connections; reset must not wait on them, and they
    must work again on their next use (the app's engine checks a connection before using it)."""
    running_api = create_engine(demo, pool_pre_ping=True)
    try:
        with running_api.connect() as conn:
            assert conn.scalar(text("SELECT count(*) FROM grants")) == 1

        reset(_url(demo), confirm=demo.database)

        with running_api.connect() as conn:
            assert conn.scalar(text("SELECT count(*) FROM grants")) == 0
    finally:
        running_api.dispose()


def test_a_name_that_does_not_match_drops_nothing(demo):
    with pytest.raises(ResetError, match="doesn't match"):
        reset(_url(demo), confirm="capybara")

    assert _counts(demo) == UNTOUCHED


@pytest.mark.parametrize("name", ["postgres", "template0", "template1"])
def test_the_server_s_own_databases_are_never_reset(demo, name):
    with pytest.raises(ResetError, match="never"):
        reset(_url(demo.set(database=name)), confirm=name)


def test_a_url_without_a_database_is_refused():
    with pytest.raises(ResetError, match="names no database"):
        reset("postgresql+psycopg://capybara:capybara@localhost:5432", confirm="")


def test_a_login_that_cannot_create_databases_is_refused(probe):
    with pytest.raises(ResetError, match="MIGRATION_DATABASE_URL"):
        reset(_url(probe), confirm=probe.database)

    assert _counts(_as_owner(probe)) == UNTOUCHED


def test_a_login_that_may_create_but_does_not_own_the_database_is_refused(server, probe):
    with server.connect() as conn:
        conn.execute(text(f'ALTER ROLE "{PROBE}" CREATEDB'))

    with pytest.raises(ResetError, match="belongs to"):
        reset(_url(probe), confirm=probe.database)

    assert _counts(_as_owner(probe)) == UNTOUCHED


def test_an_owner_that_could_drop_but_not_create_is_refused_before_dropping(server, probe):
    """The dangerous case: a login that owns the database could drop it, then fail to create it,
    and the demo would be gone. Reset checks both rights before it drops anything."""
    with server.connect() as conn:
        conn.execute(text(f'ALTER DATABASE "{probe.database}" OWNER TO "{PROBE}"'))

    with pytest.raises(ResetError, match="can't create databases"):
        reset(_url(probe), confirm=probe.database)

    assert _counts(_as_owner(probe)) == UNTOUCHED


def test_the_command_needs_the_name(monkeypatch):
    with pytest.raises(SystemExit) as exit_:
        reset_module.main([])
    assert exit_.value.code == 2


def test_the_command_reports_a_refusal_without_a_traceback(monkeypatch, capsys):
    settings = Settings(migration_database_url="postgresql+psycopg://u:p@localhost:5432/capybara")
    monkeypatch.setattr(reset_module, "get_settings", lambda: settings)

    assert reset_module.main(["--drop", "something-else"]) == 1
    err = capsys.readouterr().err
    assert "doesn't match" in err
    assert "Traceback" not in err


def test_the_command_needs_the_owner_s_url(monkeypatch, capsys):
    monkeypatch.setattr(reset_module, "get_settings", lambda: Settings(migration_database_url=""))

    assert reset_module.main(["--drop", "capybara"]) == 1
    assert "MIGRATION_DATABASE_URL is not set" in capsys.readouterr().err


def test_the_command_resets_and_says_what_comes_next(demo, monkeypatch, capsys):
    settings = Settings(migration_database_url=_url(demo))
    monkeypatch.setattr(reset_module, "get_settings", lambda: settings)

    assert reset_module.main(["--drop", demo.database]) == 0

    out = capsys.readouterr().out
    assert f"{demo.database!r} is empty" in out
    assert "python -m app.modules.sources.seed" in out
    assert "python -m app.modules.sources.cli --all" in out
    assert _counts(demo)["grants"] == 0


# Found in review of #54


def test_a_failure_after_the_drop_says_the_database_was_dropped(demo, monkeypatch):
    # Before: an error after DROP was reported as "Reset refused ... nothing was dropped", or
    # escaped as a raw traceback, while the demo database was gone or empty.
    def migrations_fail(url: str) -> None:
        raise RuntimeError("alembic failed")

    monkeypatch.setattr(reset_module, "_migrate", migrations_fail)
    with pytest.raises(reset_module.ResetIncomplete, match="was dropped") as failed:
        reset(_url(demo), confirm=demo.database)
    assert not isinstance(failed.value, ResetError)  # not "nothing was dropped"


def test_the_command_reports_a_failure_after_the_drop_without_a_traceback(
    demo, monkeypatch, capsys
):
    settings = Settings(migration_database_url=_url(demo))
    monkeypatch.setattr(reset_module, "get_settings", lambda: settings)

    def migrations_fail(url: str) -> None:
        raise RuntimeError("alembic failed")

    monkeypatch.setattr(reset_module, "_migrate", migrations_fail)
    assert reset_module.main(["--drop", demo.database]) == 2
    err = capsys.readouterr().err
    assert f"{demo.database!r} was dropped" in err and "Run the reset again" in err
    assert "Traceback" not in err and "refused" not in err


def test_an_owner_that_cannot_end_other_connections_is_refused_before_dropping(server, probe):
    # DROP ... WITH (FORCE) ends the API's connections, which a non-superuser may do only as a
    # member of pg_signal_backend. Without it, the drop would fail part way.
    with server.connect() as conn:
        conn.execute(text(f'ALTER ROLE "{PROBE}" CREATEDB'))
        conn.execute(text(f'ALTER DATABASE "{probe.database}" OWNER TO "{PROBE}"'))

    with pytest.raises(ResetError, match="can't end other logins' connections"):
        reset(_url(probe), confirm=probe.database)

    assert _counts(_as_owner(probe)) == UNTOUCHED
