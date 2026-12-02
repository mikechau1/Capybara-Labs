"""Which pages exist and who sees them. Add a page with one line in PAGES.

Hiding a page is a convenience only: the API still enforces every permission.

The inbox's title carries its pending count for owners, e.g. "Access requests inbox (2)"
(card M4-05). If the count can't be read, the plain title shows: the menu never fails.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass

import streamlit as st
from streamlit.runtime.scriptrunner import get_script_run_ctx

from core import api_client
from views import access_inbox, audit, chat, home, my_requests, policies, sources


def everyone(me: dict) -> bool:
    return True


def owner(me: dict) -> bool:
    return me["role"] == "owner"


def owner_or_admin(me: dict) -> bool:
    return me["role"] == "owner" or me["is_admin"]


@dataclass(frozen=True)
class PageSpec:
    key: str
    title: str
    icon: str
    section: str
    render: Callable[[], None]
    visible_to: Callable[[dict], bool]


PAGES = [
    PageSpec("home", "Home", ":material/home:", "Workspace", home.render, everyone),
    PageSpec("chat", "Ask", ":material/chat:", "Workspace", chat.render, everyone),
    PageSpec(
        "my_requests",
        "My access requests",
        ":material/outgoing_mail:",
        "Workspace",
        my_requests.render,
        everyone,
    ),
    PageSpec(
        "access_inbox",
        "Access requests inbox",
        ":material/inbox:",
        "Department",
        access_inbox.render,
        owner,
    ),
    PageSpec(
        "policies", "Policies", ":material/policy:", "Department", policies.render, owner_or_admin
    ),
    PageSpec("audit", "Audit log", ":material/history:", "Oversight", audit.render, owner_or_admin),
    PageSpec(
        "sources", "Sources", ":material/database:", "Oversight", sources.render, owner_or_admin
    ),
]


def visible_pages(me: dict) -> list[PageSpec]:
    return [page for page in PAGES if page.visible_to(me)]


# The menu is built on every rerun of every page; the count is kept this long in the session
# instead of asking the API each time, and forgotten at once after a decision.
COUNT_SECONDS = 30.0
_COUNT_KEY = "_pending_count"


def pending_count() -> int | None:
    """Requests waiting in the caller's inbox, or None when that can't be read. Within a script
    run it is kept for COUNT_SECONDS (see `forget_pending_count`)."""
    if get_script_run_ctx(suppress_warning=True) is None:
        return _read_pending_count()  # not inside a Streamlit run: no session to keep it in
    kept = st.session_state.get(_COUNT_KEY)
    now = time.monotonic()
    if kept is not None and now - kept[0] < COUNT_SECONDS:
        return kept[1]
    count = _read_pending_count()
    st.session_state[_COUNT_KEY] = (now, count)
    return count


def forget_pending_count() -> None:
    """After a decision, so the menu shows the new count on the next run."""
    if get_script_run_ctx(suppress_warning=True) is not None:
        st.session_state.pop(_COUNT_KEY, None)


def _read_pending_count() -> int | None:
    try:
        requests = api_client.get("/access-requests/inbox")
    except (api_client.ApiError, ValueError):  # ValueError: a reply that isn't JSON
        return None
    if not isinstance(requests, list):
        return None
    return sum(1 for r in requests if isinstance(r, dict) and r.get("status") == "pending")


def page_title(spec: PageSpec) -> str:
    if spec.key == "access_inbox" and (count := pending_count()):
        return f"{spec.title} ({count})"
    return spec.title


def build_navigation(me: dict):
    sections: dict[str, list] = {}
    for spec in visible_pages(me):
        page = st.Page(
            spec.render,
            title=page_title(spec),
            icon=spec.icon,
            url_path=spec.key,
            default=spec.key == "home",
        )
        sections.setdefault(spec.section, []).append(page)
    return st.navigation(sections)
