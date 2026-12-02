"""Sources: sync status and "Sync now". Card M4-10 owns this file.

Department owners see their own department's sources, app admins see all of them (the API
decides). Each row shows how many items are searchable, when the source last synced, and the
error if that sync failed. While any source is syncing, the list refreshes itself every few
seconds, so a "Sync now" shows its result without reloading the page.
"""

import time
from datetime import UTC, datetime

import streamlit as st

from components.common import dev_label, show_api_error
from core import api_client

POLL_SECONDS = 3
# After a Sync now, keep refreshing this long even if no source shows "running" yet: the run
# starts in the background just after the API answers, so the first reload can come too soon.
GRACE_SECONDS = 15
_POLLING = "sources_polling"  # session_state: is a source syncing, so the list should refresh?
_POLL_UNTIL = "sources_poll_until"  # session_state: time.monotonic() the grace period ends
_STARTED = "sources_sync_started"  # session_state: the source a Sync now just started

SOURCE_TYPES = {"docs": "Docs", "tickets": "Tickets", "discord": "Discord"}
STATUS = {
    "ok": ":green-badge[:material/check_circle: Synced]",
    "running": ":blue-badge[:material/sync: Syncing]",
    "failed": ":red-badge[:material/error: Failed]",
    "never": ":gray-badge[:material/schedule: Never synced]",
}


def render() -> None:
    st.title("Sources")
    dev_label("M4-10")
    st.caption(
        "Every source syncs on its own every few minutes. **Sync now** brings one up to date "
        "straight away; new and changed items are searchable once it finishes."
    )
    # Shown after the rerun that _sync_now asks for, so the rerun can't swallow it.
    started = st.session_state.pop(_STARTED, None)
    if started:
        st.toast(f"Syncing {started}…", icon=":material/sync:")
    # The fragment's refresh interval is fixed when it is created, so the list turns polling
    # on and off by changing this flag and rerunning the page.
    polling = st.session_state.get(_POLLING, False)
    st.fragment(run_every=POLL_SECONDS if polling else None)(_source_list)()


def _source_list() -> None:
    try:
        sources = api_client.get("/sources")
    except api_client.ApiError as err:
        show_api_error(err)
        return

    syncing = any(source["last_sync_status"] == "running" for source in sources)
    polling = syncing or time.monotonic() < st.session_state.get(_POLL_UNTIL, 0.0)
    if polling != st.session_state.get(_POLLING, False):
        st.session_state[_POLLING] = polling
        st.rerun()

    if not sources:
        st.info(
            "No sources are registered yet. To add the demo company's sources, run "
            "`python -m app.modules.sources.seed` in the api container."
        )
        return

    now = datetime.now(UTC)
    for source in sources:
        _source_row(source, now)


def _source_row(source: dict, now: datetime) -> None:
    status = source["last_sync_status"]
    with st.container(border=True):
        name_col, status_col, action_col = st.columns([3, 3, 1], vertical_alignment="center")
        name_col.markdown(f"**{source['name']}**")
        items = source["item_count"]
        name_col.caption(
            f"{source['department'].title()} · "
            f"{SOURCE_TYPES.get(source['source_type'], source['source_type'])} · "
            f"{items} {'item' if items == 1 else 'items'}"
        )
        when = f" · {_ago(source['last_sync_at'], now)}" if source.get("last_sync_at") else ""
        status_col.markdown(STATUS.get(status, status) + when)
        if status == "failed" and source.get("last_error"):
            status_col.error(source["last_error"], icon=":material/error:")
        if action_col.button(
            "Sync now",
            key=f"sync-{source['id']}",
            disabled=status == "running",
            width="stretch",
        ):
            _sync_now(source)


def _sync_now(source: dict) -> None:
    try:
        api_client.post(f"/sources/{source['id']}/sync")
    except api_client.ApiError as err:
        if err.status_code != 409:  # 409: it's already syncing, which is what was asked for
            show_api_error(err)
            return
    st.session_state[_STARTED] = source["name"]
    st.session_state[_POLL_UNTIL] = time.monotonic() + GRACE_SECONDS
    st.session_state[_POLLING] = True
    st.rerun()


def _ago(iso_time: str, now: datetime) -> str:
    then = datetime.fromisoformat(iso_time)
    seconds = int((now - then).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return then.astimezone(UTC).strftime("%b %d, %H:%M UTC")
