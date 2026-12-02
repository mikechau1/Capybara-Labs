"""Sources for the latest answer. Card M3-08 owns this file.

Each source is headed by its number, the same [n] the answer cites, and the heading is the
target of that citation's link (anchor `source-n`, see components/answer.py). Titles and
snippets are a document's own words, from any connector (a Discord message included), so they
are shown with `st.text`, which renders no markdown or HTML: a title can't turn into a link or
an image.
"""

import streamlit as st

from components.common import item_caption
from components.document_viewer import open_document, web_link


def source_anchor(number: int) -> str:
    return f"source-{number}"


def render_sources_panel(sources: list[dict]) -> None:
    st.subheader("Sources")
    if not sources:
        st.caption("Sources for the latest answer appear here.")
        return
    for source in sorted(sources, key=lambda s: s["number"]):
        with st.container(border=True):
            render_source(source, anchor=True, key="panel")


def render_source(source: dict, anchor: bool = False, key: str = "") -> None:
    """One source. `anchor` only in the panel, so each number has one link target. `key` tells
    apart the places one source is drawn (the panel, an earlier turn's list)."""
    number = source["number"]
    if anchor:
        st.subheader(f"\\[{number}\\]", anchor=source_anchor(number))
    else:
        st.markdown(f"**\\[{number}\\]**")
    st.text(source["title"])
    st.caption(item_caption(source))
    st.text(source["snippet"])
    # Open: the whole document in the viewer (issue #56), or else a real web page. A ticket
    # count (card M4-08) has neither; a docs path or the tickets' placeholder is never a link.
    document_id = source.get("document_id")
    if document_id:
        if st.button("Open", key=f"open-{key}-{number}-{document_id}"):
            open_document(document_id)
    elif link := web_link(source.get("link")):
        st.link_button("Open", link)
