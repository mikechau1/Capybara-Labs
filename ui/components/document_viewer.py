"""The document viewer (issue #56): a cited doc or ticket, whole, in a dialog.

    open_document(document_id)   # from a source's "Open" button

The API (GET /documents/{id}) returns it only if the user's access allows its pool, and
answers 404 otherwise, the same as for a document that no longer exists, so this says only
that it isn't available. Every view is in the audit log.

The text is a document's own words, from any connector. It is laid out by kind (headings,
lists, tables, ticket fields, chat messages: components/document_body.py), and every character
of it is shown as written: no markdown, links or images. Its original is linked only when
that is a real web address (`web_link`): a docs file's link is a path in the repo, and the mock
tickets' and the saved Discord copy's are placeholders, so none of those open anywhere.
"""

from urllib.parse import urlparse

import streamlit as st

from components.common import item_caption, show_api_error
from components.document_body import ORIGIN_ICONS, blocks, escape, origin, render_blocks
from core import api_client

NOT_AVAILABLE = "This document isn't available to you, or it no longer exists."
# Reserved names (RFC 2606, 6761) never resolve: the mock tickets' links use .example (M4-07).
_RESERVED = (".example", ".test", ".invalid", ".localhost")


def web_link(link: str | None) -> str | None:
    """`link` if it is an https address that can open somewhere, else None."""
    parsed = urlparse(link or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or host.endswith(_RESERVED) or host in _RESERVED:
        return None
    return link


@st.dialog("Document", width="large")
def open_document(document_id: str) -> None:
    try:
        document = api_client.get(f"/documents/{document_id}")
    except api_client.ApiError as err:
        if err.status_code == 404:
            st.warning(NOT_AVAILABLE)
        else:
            show_api_error(err)
        return
    st.subheader(escape(document["title"]), anchor=False)
    st.caption(item_caption(document))
    if where := origin(document):
        st.caption(f"{ORIGIN_ICONS.get(document['source_type'], '')} {escape(where)}".strip())
    original = web_link(document.get("link"))
    if original:
        st.link_button("Open the original", original)
    st.divider()
    found = blocks(document["source_type"], document["title"], document["text"] or "")
    if found:
        render_blocks(found)
    else:
        st.caption("(This document has no text.)")
