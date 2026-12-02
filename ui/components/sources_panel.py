"""Sources for the latest answer. Card M3-08 owns this file.

Each source is headed by its number, the same [n] the answer cites, and the heading is the
target of that citation's link (anchor `source-n`, see components/answer.py). Titles and
snippets are a document's own words, from any connector (a Discord message included), so they
are shown with `st.text`, which renders no markdown or HTML: a title can't turn into a link or
an image.
"""

import streamlit as st


def source_anchor(number: int) -> str:
    return f"source-{number}"


def render_sources_panel(sources: list[dict]) -> None:
    st.subheader("Sources")
    if not sources:
        st.caption("Sources for the latest answer appear here.")
        return
    for source in sorted(sources, key=lambda s: s["number"]):
        with st.container(border=True):
            render_source(source, anchor=True)


def render_source(source: dict, anchor: bool = False) -> None:
    """One source. `anchor` only in the panel, so each number has one link target."""
    number = source["number"]
    if anchor:
        st.subheader(f"\\[{number}\\]", anchor=source_anchor(number))
    else:
        st.markdown(f"**\\[{number}\\]**")
    st.text(source["title"])
    st.caption(f"{source['department'].title()} · {source['source_type']}")
    st.text(source["snippet"])
    if source["link"]:  # a ticket count (card M4-08) is counted live and has nothing to open
        st.link_button("Open", source["link"])
