"""Issue #56: a cited doc or ticket opens, whole, in the viewer; links open only real pages."""

import pytest
from streamlit.testing.v1 import AppTest

from components.document_body import escape
from components.document_viewer import NOT_AVAILABLE, web_link
from core import api_client
from core.api_client import ApiError

DOC_ID = "8f2c7a52-6c1e-4f7e-9d36-3f1b0c2a9e11"
DOCUMENT = {
    "id": DOC_ID,
    "title": "Q4 vendor payments hold",
    "department": "finance",
    "source_type": "docs",
    "sensitivity": "internal",
    "link": "seed/docs/finance/internal/q4-vendor-payments-hold.md",
    "updated_at": None,
    "text": "Q4 vendor payments have been on hold since November 4.\n\n[evil](https://evil.example)",
}


def source(**fields) -> dict:
    return {
        "number": 1,
        "title": DOCUMENT["title"],
        "department": "finance",
        "source_type": "docs",
        "link": DOCUMENT["link"],
        "snippet": "Q4 vendor payments have been on hold.",
        "document_id": DOC_ID,
    } | fields


class FakeApi:
    def __init__(self, document=None, error=None):
        self.document, self.error = document, error
        self.paths: list[str] = []

    def __call__(self, method, path, **kwargs):
        self.paths.append(path)
        if self.error:
            raise self.error
        return self.document


def _panel(sources: list[dict]) -> None:
    from components.sources_panel import render_sources_panel

    render_sources_panel(sources)


def panel(monkeypatch, api: FakeApi, *sources: dict) -> AppTest:
    monkeypatch.setattr(api_client, "_request", api)
    return AppTest.from_function(_panel, kwargs={"sources": list(sources)}).run()


def texts(at: AppTest) -> list[str]:
    return [t.value for t in at.text]


@pytest.mark.parametrize(
    ("link", "opens"),
    [
        ("https://discord.com/channels/1/2/3", True),
        ("seed/docs/finance/internal/q4-vendor-payments-hold.md", False),  # a repo path
        ("https://tickets.capybara-labs.example/browse/FIN-1042", False),  # the placeholder
        ("https://discord.example/channels/1/2/3", False),  # Discord read from the saved copy
        ("http://discord.com/channels/1", False),  # not https
        ("javascript:alert(1)", False),
        ("", False),
        (None, False),
    ],
)
def test_only_real_https_addresses_count_as_web_links(link, opens):
    assert (web_link(link) is not None) is opens


def test_open_shows_the_whole_document_laid_out_and_as_written(monkeypatch):
    api = FakeApi(DOCUMENT)
    at = panel(monkeypatch, api, source())
    assert not at.get("link_button")  # a docs path is never a link
    at.button[0].click().run()
    assert not at.exception
    assert api.paths == [f"/documents/{DOC_ID}"]
    shown = [m.value for m in at.markdown]
    # Each paragraph, every character as written; nothing in it is read as markdown.
    assert escape("Q4 vendor payments have been on hold since November 4.") in shown
    assert any(m.endswith(escape("[evil](https://evil.example)")) for m in shown)
    assert not any("](" in m or "https://" in m for m in shown)
    # Tied to its source: the file it came from, under the title.
    where = ":material/description: " + escape("File " + DOCUMENT["link"])
    assert where in [c.value for c in at.caption]
    # Says how widely it may be read, like the sources panel.
    assert any(c.value == "Finance · Docs · :material/lock: Internal" for c in at.caption)


def test_a_discord_source_links_its_original_in_the_viewer(monkeypatch):
    discord = DOCUMENT | {"source_type": "discord", "link": "https://discord.com/channels/1/2/3"}
    at = panel(monkeypatch, FakeApi(discord), source(source_type="discord", link=discord["link"]))
    at.button[0].click().run()
    assert [b.proto.url for b in at.get("link_button")] == [discord["link"]]


def test_a_document_that_isnt_available_says_so(monkeypatch):
    at = panel(monkeypatch, FakeApi(error=ApiError(404, "No document with that ID.")), source())
    at.button[0].click().run()
    assert not at.exception
    assert NOT_AVAILABLE in [w.value for w in at.warning]


def test_a_source_with_no_document_and_no_web_page_has_nothing_to_open(monkeypatch):
    # A ticket count (card M4-08), or an answer stored before the viewer existed.
    old_docs = source(document_id=None)
    at = panel(monkeypatch, FakeApi(), old_docs)
    assert not at.button and not at.get("link_button")


def test_a_source_with_no_document_still_links_a_real_page(monkeypatch):
    old_discord = source(document_id=None, link="https://discord.com/channels/1/2/3")
    at = panel(monkeypatch, FakeApi(), old_discord)
    assert [b.proto.url for b in at.get("link_button")] == ["https://discord.com/channels/1/2/3"]
