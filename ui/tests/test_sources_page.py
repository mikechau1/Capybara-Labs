"""The Sources page (card M4-10), against a fake API."""

from datetime import UTC, datetime, timedelta

import pytest
from streamlit.testing.v1 import AppTest

from core import api_client
from core.api_client import ApiError
from views import sources

NOW = datetime.now(UTC)


def row(name: str, status: str = "ok", **changes) -> dict:
    return {
        "id": f"id-{name}",
        "name": name,
        "department": "engineering",
        "source_type": "docs",
        "default_sensitivity": None,
        "item_count": 6,
        "last_sync_at": (NOW - timedelta(minutes=4)).isoformat() if status != "never" else None,
        "last_sync_status": status,
        "last_error": None,
    } | changes


class FakeApi:
    def __init__(self, rows: list[dict], sync_error: ApiError | None = None) -> None:
        self.rows = rows
        self.sync_error = sync_error
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method: str, path: str, **kwargs):
        self.calls.append((method, path))
        if (method, path) == ("GET", "/sources"):
            if isinstance(self.rows, ApiError):
                raise self.rows
            return self.rows
        if method == "POST" and path.endswith("/sync"):
            if self.sync_error:
                raise self.sync_error
            return {"source": path.split("/")[2], "status": "started"}
        raise AssertionError(f"unexpected call {method} {path}")


def _page() -> None:
    from views import sources

    sources.render()


def open_page(monkeypatch, api: FakeApi) -> AppTest:
    monkeypatch.setattr(api_client, "_request", api)
    return AppTest.from_function(_page).run()


def text_of(at: AppTest) -> str:
    return " ".join([m.value for m in at.markdown] + [c.value for c in at.caption])


def test_each_source_shows_its_department_type_items_and_last_sync(monkeypatch):
    rows = [
        row("engineering-discord", source_type="discord", item_count=1),
        row("engineering-docs"),
    ]
    at = open_page(monkeypatch, FakeApi(rows))
    assert not at.exception
    text = text_of(at)
    assert "**engineering-discord**" in text
    assert "Engineering · Discord · 1 item" in text
    assert "Engineering · Docs · 6 items" in text
    assert "Synced]" in text and "4 min ago" in text
    assert [b.label for b in at.button] == ["Sync now", "Sync now"]


def test_a_failed_source_shows_its_error(monkeypatch):
    rows = [row("finance-discord", "failed", last_error="401: Unauthorized"), row("finance-docs")]
    at = open_page(monkeypatch, FakeApi(rows))
    assert not at.exception
    assert [e.value for e in at.error] == ["401: Unauthorized"]
    assert "Failed]" in text_of(at)


def test_a_source_never_synced_says_so(monkeypatch):
    at = open_page(monkeypatch, FakeApi([row("new-source", "never", item_count=0)]))
    assert "Never synced]" in text_of(at)
    assert "0 items" in text_of(at)


def test_sync_now_starts_the_source_and_the_list_starts_refreshing(monkeypatch):
    api = FakeApi([row("engineering-docs")])
    at = open_page(monkeypatch, api)
    at.button(key="sync-id-engineering-docs").click().run()

    assert not at.exception
    assert ("POST", "/sources/id-engineering-docs/sync") in api.calls
    assert at.session_state["sources_polling"] is True
    assert [t.value for t in at.toast] == ["Syncing engineering-docs…"]


def test_the_list_keeps_refreshing_until_the_background_run_shows_up(monkeypatch):
    # The first reload after Sync now can beat the run to its lock: still "ok", keep polling.
    clock = [1000.0]
    monkeypatch.setattr(sources.time, "monotonic", lambda: clock[0])
    api = FakeApi([row("engineering-docs")])
    at = open_page(monkeypatch, api)
    at.button(key="sync-id-engineering-docs").click().run()
    assert at.session_state["sources_polling"] is True

    clock[0] += sources.GRACE_SECONDS + 1  # the run never showed up (or finished unseen)
    at.run()
    assert at.session_state["sources_polling"] is False


def test_a_syncing_source_cannot_be_started_again_and_the_list_refreshes(monkeypatch):
    at = open_page(monkeypatch, FakeApi([row("engineering-docs", "running")]))
    assert not at.exception
    assert at.button(key="sync-id-engineering-docs").disabled
    assert "Syncing]" in text_of(at)
    assert at.session_state["sources_polling"] is True


def test_refreshing_stops_once_nothing_is_syncing(monkeypatch):
    api = FakeApi([row("engineering-docs", "running")])
    at = open_page(monkeypatch, api)
    assert at.session_state["sources_polling"] is True
    api.rows = [row("engineering-docs", "ok")]
    at.run()
    assert at.session_state["sources_polling"] is False
    assert not at.button(key="sync-id-engineering-docs").disabled


def test_sync_now_on_a_source_already_syncing_just_follows_it(monkeypatch):
    conflict = ApiError(409, "engineering-docs is already syncing.", "sync_running")
    at = open_page(monkeypatch, FakeApi([row("engineering-docs")], sync_error=conflict))
    at.button(key="sync-id-engineering-docs").click().run()
    assert not at.exception
    assert not at.error
    assert at.session_state["sources_polling"] is True


def test_sync_now_refused_shows_why(monkeypatch):
    refused = ApiError(403, "Only an app admin or that department's owner can sync this source.")
    at = open_page(monkeypatch, FakeApi([row("finance-docs")], sync_error=refused))
    at.button(key="sync-id-finance-docs").click().run()
    assert not at.exception
    assert [w.value for w in at.warning] == ["You don't have permission to view this."]
    assert not at.toast


def test_no_sources_says_how_to_add_them(monkeypatch):
    at = open_page(monkeypatch, FakeApi([]))
    assert "python -m app.modules.sources.seed" in at.info[0].value


def test_the_api_refusing_the_list_shows_the_usual_message(monkeypatch):
    at = open_page(monkeypatch, FakeApi(ApiError(403, "Only owners and admins.")))
    assert not at.exception
    assert [w.value for w in at.warning] == ["You don't have permission to view this."]


@pytest.mark.parametrize(
    ("ago", "expected"),
    [
        (timedelta(seconds=20), "just now"),
        (timedelta(minutes=4, seconds=59), "4 min ago"),
        (timedelta(hours=3), "3 h ago"),
    ],
)
def test_last_sync_times_read_naturally(ago, expected):
    assert sources._ago((NOW - ago).isoformat(), NOW) == expected


def test_an_old_sync_shows_the_date():
    then = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
    assert sources._ago("2026-11-02T09:30:00Z", then + timedelta(days=3)) == "Nov 02, 09:30 UTC"
