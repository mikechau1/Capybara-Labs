"""Card M2-05: the docs connector (a folder of Markdown and PDF files).

Unit tests use a temporary folder. The last tests run the real seed docs (card M2-06) through
the ingestion pipeline (card M2-04) on the test database.
"""

import io
import logging
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.modules.sources import pipeline
from app.modules.sources.connectors.docs import (
    REPO_ROOT,
    DocsConnector,
    DocsFolderError,
    folder_sensitivity,
    markdown_to_text,
    split_front_matter,
)
from app.modules.sources.models import Chunk, Document, Source
from app.modules.sources.seed import read_inventory, seed
from app.shared.types import Sensitivity, SourceType
from tests import factories as make


def make_pdf(pages: list[str], title: str | None = None) -> bytes:
    """A small, valid PDF with one line of text per page (Helvetica), built by hand."""
    n = len(pages)
    page_ids = [4 + 2 * i for i in range(n)]
    info_id = 4 + 2 * n
    kids = " ".join(f"{p} 0 R" for p in page_ids)
    objects: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode(),
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    for page_text, page_id in zip(pages, page_ids, strict=True):
        escaped = page_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode()
        objects[page_id] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (page_id + 1)
        )
        objects[page_id + 1] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)
    if title is not None:
        objects[info_id] = f"<< /Title ({title}) >>".encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for number in sorted(objects):
        offsets[number] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (number, objects[number])
    size = max(objects) + 1
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    for number in range(1, size):
        out += (
            f"{offsets[number]:010d} 00000 n \n" if number in offsets else "0000000000 65535 f \n"
        ).encode()
    info = f" /Info {info_id} 0 R" if title is not None else ""
    out += f"trailer\n<< /Size {size} /Root 1 0 R{info} >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def write(root: Path, relative: str, content: str | bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    return path


def fetch_all(connector: DocsConnector, cursor: str | None = None) -> dict:
    return {item.external_id: item for item in connector.fetch(cursor)}


MARKDOWN = """---
title: Q4 vendor payments hold
sensitivity: internal
---

# Q4 vendor payments hold

Payments are **on hold** until the bank accepts [pain.001 v03](https://bank.example.com/v03).
"""


# Reading files


def test_a_markdown_file_becomes_one_item(tmp_path):
    path = write(tmp_path, "docs/finance/hold.md", MARKDOWN)
    connector = DocsConnector("docs/finance", root=tmp_path)

    [item] = connector.fetch(None)

    assert item.external_id == "hold.md"
    assert item.title == "Q4 vendor payments hold"
    assert item.sensitivity == Sensitivity.INTERNAL
    assert item.link == "docs/finance/hold.md"
    assert item.updated_at == datetime.fromtimestamp(path.stat().st_mtime, UTC)
    assert item.text == (
        "Q4 vendor payments hold\n\nPayments are on hold until the bank accepts pain.001 v03."
    )
    assert "sensitivity" not in item.text and "---" not in item.text


def test_a_pdf_gives_its_text_and_its_metadata_title(tmp_path):
    write(tmp_path, "docs/restricted/plan.pdf", make_pdf(["First page.", "Second page."], "Plan"))
    [item] = DocsConnector("docs", root=tmp_path).fetch(None)
    assert item.external_id == "restricted/plan.pdf"
    assert item.title == "Plan"
    assert item.text == "First page.\n\nSecond page."
    assert item.sensitivity == Sensitivity.RESTRICTED  # from the folder name


def test_a_pdf_without_a_title_uses_its_file_name(tmp_path):
    write(tmp_path, "docs/q4-report.pdf", make_pdf(["Numbers."]))
    [item] = DocsConnector("docs", root=tmp_path).fetch(None)
    assert item.title == "q4-report"
    assert item.sensitivity is None  # no label anywhere: the pipeline decides (restricted)


@pytest.mark.parametrize("damage", ["corrupt", "encrypted"])
def test_an_unreadable_pdf_is_stored_without_text_and_the_run_goes_on(tmp_path, caplog, damage):
    if damage == "corrupt":
        content = b"%PDF-1.4 this is not really a pdf"
    else:
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf(["Secret."]))))
        writer.encrypt("a password nobody gave us")
        buffer = io.BytesIO()
        writer.write(buffer)
        content = buffer.getvalue()
    write(tmp_path, "docs/internal/bad.pdf", content)
    write(tmp_path, "docs/internal/good.md", "Fine.")

    with caplog.at_level(logging.WARNING):
        items = fetch_all(DocsConnector("docs", root=tmp_path))

    assert items["internal/bad.pdf"].text == ""
    assert items["internal/bad.pdf"].title == "bad"
    assert items["internal/good.md"].text == "Fine."
    assert "PDF could not be read; stored without text" in caplog.text


def test_title_falls_back_to_the_first_heading_then_the_file_name(tmp_path):
    write(tmp_path, "docs/a.md", "Intro line.\n\n## Release checklist ##\n\nSteps.")
    write(tmp_path, "docs/b-notes.markdown", "No heading at all.")
    items = fetch_all(DocsConnector("docs", root=tmp_path))
    assert items["a.md"].title == "Release checklist"
    assert items["b-notes.markdown"].title == "b-notes"


def test_hidden_files_and_other_types_are_ignored(tmp_path):
    write(tmp_path, "docs/keep.md", "Keep.")
    write(tmp_path, "docs/UPPER.MD", "Upper case suffix.")
    for ignored in (".gitkeep", ".DS_Store", "notes.txt", "data.csv", ".drafts/secret.md"):
        write(tmp_path, f"docs/{ignored}", "x")
    connector = DocsConnector("docs", root=tmp_path)
    assert set(fetch_all(connector)) == {"keep.md", "UPPER.MD"}
    assert connector.current_ids() == {"keep.md", "UPPER.MD"}


def test_text_that_is_not_utf8_is_still_read(tmp_path):
    write(tmp_path, "docs/latin.md", "Caf\xe9 receipts".encode("latin-1"))
    write(tmp_path, "docs/bom.md", "﻿---\ntitle: With BOM\n---\nBody.".encode())
    items = fetch_all(DocsConnector("docs", root=tmp_path))
    assert items["latin.md"].text == "Caf� receipts"
    assert items["bom.md"].title == "With BOM"


# Labels


@pytest.mark.parametrize(
    ("path", "front_matter", "expected"),
    [
        ("docs/internal/a.md", "sensitivity: internal", Sensitivity.INTERNAL),
        ("docs/a.md", "sensitivity: Public", Sensitivity.PUBLIC),
        ("docs/a.md", 'sensitivity: "restricted"', Sensitivity.RESTRICTED),
        ("docs/a.md", "sensitivity: secret", Sensitivity.RESTRICTED),  # unknown -> restricted
        ("docs/a.md", "sensitivity:", Sensitivity.RESTRICTED),
        ("docs/a.md", "title: x", None),  # no label: the source default applies
        ("docs/restricted/a.md", "sensitivity: public", Sensitivity.RESTRICTED),  # stricter wins
        ("docs/public/a.md", "sensitivity: internal", Sensitivity.INTERNAL),
        ("docs/public/a.md", "title: x", Sensitivity.PUBLIC),
    ],
)
def test_markdown_labels(tmp_path, path, front_matter, expected):
    write(tmp_path, path, f"---\n{front_matter}\n---\nBody.")
    [item] = DocsConnector("docs", root=tmp_path).fetch(None)
    assert item.sensitivity == expected


def test_a_disagreement_between_front_matter_and_folder_is_logged(tmp_path, caplog):
    write(tmp_path, "docs/restricted/a.md", "---\nsensitivity: public\n---\nBody.")
    with caplog.at_level(logging.WARNING):
        list(DocsConnector("docs", root=tmp_path).fetch(None))
    assert "front matter and folder disagree" in caplog.text


def test_the_registered_folder_can_carry_the_label_too(tmp_path):
    write(tmp_path, "docs/internal/handbook.pdf", make_pdf(["Hello."]))
    [item] = DocsConnector("docs/internal", root=tmp_path).fetch(None)
    assert item.external_id == "handbook.pdf"
    assert item.sensitivity == Sensitivity.INTERNAL


def test_folder_labels_count_only_whole_folder_names():
    assert folder_sensitivity("docs/public-site/a.pdf") is None
    assert folder_sensitivity("docs/RESTRICTED/a.pdf") == Sensitivity.RESTRICTED
    assert folder_sensitivity("public/restricted/a.pdf") == Sensitivity.RESTRICTED
    assert folder_sensitivity("docs/public.pdf") is None  # the file name doesn't count


# Front matter and Markdown


def test_front_matter_values_may_contain_colons_and_quotes():
    meta, body = split_front_matter("---\ntitle: Runbook: payments export\nowner: 'Ana'\n---\nBody")
    assert meta == {"title": "Runbook: payments export", "owner": "Ana"}
    assert body == "Body"


def test_text_without_closing_front_matter_is_all_body():
    text = "---\ntitle: never closed\nBody"
    assert split_front_matter(text) == ({}, text)


def test_markdown_is_reduced_to_what_a_reader_sees():
    body = (
        "# Title\n\n> Quoted **bold** and *italic*, `code` and ![chart](c.png).\n\n"
        "```python\nprint('kept')\n```\n\nsnake_case_name stays, 2*3*4 stays."
    )
    assert markdown_to_text(body) == (
        "Title\n\nQuoted bold and italic, code and chart.\n\n"
        "print('kept')\n\nsnake_case_name stays, 2*3*4 stays."
    )


# Folder checks


@pytest.mark.parametrize("folder", ["/etc", "../outside", "docs/../../outside"])
def test_folders_outside_the_root_are_refused(tmp_path, folder):
    (tmp_path / "docs").mkdir()
    connector = DocsConnector(folder, root=tmp_path / "docs")
    with pytest.raises(DocsFolderError):
        connector.current_ids()


def test_a_missing_folder_fails_instead_of_looking_empty(tmp_path):
    connector = DocsConnector("docs/gone", root=tmp_path)
    with pytest.raises(DocsFolderError, match="does not exist"):
        connector.current_ids()
    with pytest.raises(DocsFolderError):
        list(connector.fetch(None))


def test_a_symlink_out_of_the_folder_is_ignored(tmp_path):
    write(tmp_path, "outside/secret.md", "Not part of this source.")
    write(tmp_path, "docs/ok.md", "Fine.")
    os.symlink(tmp_path / "outside/secret.md", tmp_path / "docs/link.md")
    assert set(fetch_all(DocsConnector("docs", root=tmp_path))) == {"ok.md"}


# Cursor


def test_the_cursor_hands_over_only_files_whose_bytes_changed(tmp_path):
    write(tmp_path, "docs/a.md", "Alpha.")
    write(tmp_path, "docs/b.md", "Bravo.")
    connector = DocsConnector("docs", root=tmp_path)
    assert set(fetch_all(connector)) == {"a.md", "b.md"}
    cursor = connector.next_cursor()

    assert fetch_all(connector, cursor) == {}  # nothing changed

    os.utime(tmp_path / "docs/a.md")  # touched, same bytes
    write(tmp_path, "docs/b.md", "Bravo, edited.")
    write(tmp_path, "docs/c.md", "Charlie.")
    assert set(fetch_all(connector, cursor)) == {"b.md", "c.md"}


def test_an_edit_that_keeps_the_old_modification_time_is_still_seen(tmp_path):
    path = write(tmp_path, "docs/a.md", "Version one.")
    connector = DocsConnector("docs", root=tmp_path)
    list(connector.fetch(None))
    cursor = connector.next_cursor()
    stat = path.stat()

    path.write_text("Version two!")  # same length, then the old time put back
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    assert set(fetch_all(connector, cursor)) == {"a.md"}


def test_an_unreadable_or_foreign_cursor_means_read_everything(tmp_path):
    write(tmp_path, "docs/a.md", "Alpha.")
    connector = DocsConnector("docs", root=tmp_path)
    for cursor in (None, "", "not json", '{"v": 99, "files": {}}', '{"v": 1, "files": []}'):
        assert set(fetch_all(connector, cursor)) == {"a.md"}


def test_no_cursor_is_given_out_until_a_fetch_has_finished(tmp_path):
    write(tmp_path, "docs/a.md", "Alpha.")
    write(tmp_path, "docs/b.md", "Bravo.")
    connector = DocsConnector("docs", root=tmp_path)
    assert connector.next_cursor() is None
    fetching = connector.fetch(None)
    next(fetching)
    assert connector.next_cursor() is None  # stopped halfway: everything again next time


def test_a_file_deleted_mid_run_is_skipped(tmp_path):
    write(tmp_path, "docs/a.md", "Alpha.")
    write(tmp_path, "docs/b.md", "Bravo.")
    connector = DocsConnector("docs", root=tmp_path)
    fetching = connector.fetch(None)
    first = next(fetching)
    (tmp_path / "docs/b.md").unlink()
    assert [first.external_id, *[i.external_id for i in fetching]] == ["a.md"]
    assert '"b.md"' not in connector.next_cursor()


# Through the pipeline (test database)


def _ingest(db: Session, src: Source, connector: DocsConnector) -> pipeline.IngestReport:
    return pipeline.ingest_source(db, src, connector)


def test_seed_docs_ingest_with_the_expected_labels(db: Session):
    seed(db)
    sources = db.scalars(
        select(Source).where(Source.source_type == SourceType.DOCS).order_by(Source.name)
    ).all()
    assert [s.name for s in sources] == ["engineering-docs", "finance-docs"]

    for src in sources:
        report = _ingest(db, src, pipeline.connector_for(src))  # the real registration
        assert (report.added, report.skipped) == (9, 0)

    docs = db.scalars(select(Document)).all()
    assert len(docs) == 18
    for doc in docs:
        department, sensitivity = Path(doc.link).parts[2:4]  # seed/docs/<dept>/<label>/file
        assert (doc.department_id, doc.sensitivity.value) == (department, sensitivity)
        assert doc.source_type == SourceType.DOCS

    # Every planted canary is searchable only in the pool the inventory says it belongs to.
    for canary in (c for c in read_inventory() if c.source_type == SourceType.DOCS):
        rows = db.execute(
            select(Chunk.department_id, Chunk.source_type, Chunk.sensitivity, Document.link)
            .join(Document, Document.id == Chunk.document_id)
            .where(Chunk.text.contains(canary.canary))
        ).all()
        assert rows, f"{canary.canary} was not ingested"
        assert set(rows) == {
            (canary.department, canary.source_type, canary.sensitivity, canary.file)
        }


def test_editing_a_file_re_ingests_only_that_file(db: Session, tmp_path):
    shutil.copytree(REPO_ROOT / "seed/docs/finance", tmp_path / "docs/finance")
    src = make.source(db, "finance", SourceType.DOCS, name="finance-docs-copy")
    first = _ingest(db, src, DocsConnector("docs/finance", root=tmp_path))
    assert first.added == 9

    edited = tmp_path / "docs/finance/internal/q4-vendor-payments-hold.md"
    edited.write_text(edited.read_text() + "\nUpdate: the bank confirmed v03 support.\n")
    os.utime(tmp_path / "docs/finance/public/expense-policy.md")  # touched only
    others_before = db.execute(
        text("SELECT ctid::text, id FROM chunks WHERE document_id <> :d ORDER BY id"),
        {"d": db.scalar(select(Document.id).where(Document.external_id.like("%payments-hold.md")))},
    ).all()

    # A fresh connector, as on the next scheduled run: the cursor comes from the database.
    second = _ingest(db, src, DocsConnector("docs/finance", root=tmp_path))

    assert (second.seen, second.rechunked, second.full) == (1, 1, False)
    assert (
        others_before
        == db.execute(
            text("SELECT ctid::text, id FROM chunks WHERE document_id <> :d ORDER BY id"),
            {
                "d": db.scalar(
                    select(Document.id).where(Document.external_id.like("%payments-hold.md"))
                )
            },
        ).all()
    )
    assert any(
        "bank confirmed v03" in c.text
        for c in db.scalars(select(Chunk).execution_options(populate_existing=True))
    )


def test_deleting_and_moving_files_updates_search(db: Session, tmp_path):
    shutil.copytree(REPO_ROOT / "seed/docs/finance", tmp_path / "docs/finance")
    src = make.source(db, "finance", SourceType.DOCS, name="finance-docs-copy")
    _ingest(db, src, DocsConnector("docs/finance", root=tmp_path))

    (tmp_path / "docs/finance/restricted/vendor-bank-change-fraud.md").unlink()
    # Moving a file from internal to public relabels it: it is a new item, the old one goes.
    shutil.move(
        tmp_path / "docs/finance/internal/q4-close-calendar.md",
        tmp_path / "docs/finance/public/q4-close-calendar.md",
    )
    calendar = tmp_path / "docs/finance/public/q4-close-calendar.md"
    calendar.write_text(
        calendar.read_text().replace("sensitivity: internal", "sensitivity: public")
    )
    report = _ingest(db, src, DocsConnector("docs/finance", root=tmp_path))

    assert (report.added, report.removed) == (1, 2)
    live = {
        d.external_id: d.sensitivity
        for d in db.scalars(
            select(Document).where(~Document.deleted).execution_options(populate_existing=True)
        )
    }
    assert "restricted/vendor-bank-change-fraud.md" not in live
    assert "internal/q4-close-calendar.md" not in live
    assert live["public/q4-close-calendar.md"] == Sensitivity.PUBLIC
