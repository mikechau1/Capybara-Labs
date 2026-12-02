"""Docs connector: a folder of Markdown and PDF files. Card M2-05 owns this file.

Registered with `config = {"folder": "seed/docs/finance"}`: a path relative to the repo root (in
the API container that is `/`, so Compose mounts `./seed` at `/seed`). The folder must stay
inside the root: absolute paths, `..` and symlinks that lead out are refused.

- One file is one document. Its external ID is its path inside the folder
  (`internal/q4-vendor-payments-hold.md`) and its link is its path from the repo root.
- Markdown (`.md`, `.markdown`): `title:` and `sensitivity:` come from front matter, a block of
  `key: value` lines between two `---` lines at the top of the file. With no `title:`, the first
  `# heading` is used, then the file name. The text is the rest of the file, with Markdown
  syntax (headings, links, emphasis, code fences) reduced to plain text.
- PDF (`.pdf`, read with pypdf): the text of every page; the title from the PDF's metadata, else
  the file name. A PDF that can't be read (encrypted, corrupt) is stored without text, and a
  warning is logged; it is tried again when the file changes.
- Sensitivity:
  - a folder in the file's path (the registered folder included) named `public`, `internal`
    or `restricted` labels the file (`restricted/plan.pdf`); this is how PDFs are labelled;
  - a Markdown file's front matter labels it too; a front matter label that isn't one of the
    three counts as `restricted` (unknown means restricted, never public);
  - if a file has both and they disagree, the stricter wins and a warning is logged;
  - with neither, the item has no label of its own and the pipeline uses the source's default,
    else `restricted`.
- Files and folders whose names start with `.` are ignored, as are other file types.

The cursor is the SHA-256 of every file this connector read, so the next run reads, parses and
hands over only files whose bytes changed (or are new). That holds even when a copy keeps an
old modification time. Deleted files are found by the pipeline through `current_ids()`.
"""

import hashlib
import io
import json
import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from app.modules.sources.connectors.base import ConnectorError, SourceItem
from app.shared.types import SENSITIVITY_RANK, Sensitivity

log = logging.getLogger(__name__)

# api/app/modules/sources/connectors/docs.py -> the repo root (/ in the API container).
REPO_ROOT = Path(__file__).resolve().parents[5]

MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})
_LABELS = frozenset(label.value for label in Sensitivity)
PDF_SUFFIXES = frozenset({".pdf"})
_CURSOR_VERSION = 1


class DocsFolderError(ConnectorError):
    """The registered folder can't be used. The message holds no document text."""


class DocsConnector:
    def __init__(self, folder: str, root: Path | None = None) -> None:
        self.folder = folder
        self.root = (root or REPO_ROOT).resolve()
        self._read: dict[str, str] | None = None  # what the last complete fetch read

    def fetch(self, cursor: str | None) -> Iterator[SourceItem]:
        """Yield every file whose bytes differ from what the cursor recorded (all if None)."""
        self._read = None
        previous = _read_cursor(cursor)
        read: dict[str, str] = {}
        for external_id, path in self._files().items():
            try:
                data = path.read_bytes()
                modified = path.stat().st_mtime
            except FileNotFoundError:
                continue  # deleted since the listing; the next run won't list it either
            digest = hashlib.sha256(data).hexdigest()
            read[external_id] = digest
            if previous.get(external_id) != digest:
                yield self._item(external_id, path, data, modified)
        self._read = read

    def next_cursor(self) -> str | None:
        if self._read is None:  # fetch didn't run to the end: read everything next time
            return None
        return json.dumps(
            {"v": _CURSOR_VERSION, "files": self._read}, sort_keys=True, separators=(",", ":")
        )

    def current_ids(self) -> set[str]:
        return set(self._files())

    # Files

    def _base(self) -> Path:
        relative = Path(self.folder)
        if relative.is_absolute() or ".." in relative.parts:
            raise DocsFolderError(f"docs folder {self.folder!r} must be relative to the repo root")
        base = (self.root / relative).resolve()
        if not base.is_relative_to(self.root):
            raise DocsFolderError(f"docs folder {self.folder!r} leads outside the repo root")
        if not base.is_dir():
            raise DocsFolderError(f"docs folder {self.folder!r} does not exist")
        return base

    def _files(self) -> dict[str, Path]:
        """External ID -> path, for every Markdown and PDF file in the folder, sorted."""
        base = self._base()
        found: dict[str, Path] = {}
        for path in sorted(base.rglob("*")):
            relative = path.relative_to(base)
            if any(part.startswith(".") for part in relative.parts):
                continue
            if path.suffix.lower() not in MARKDOWN_SUFFIXES | PDF_SUFFIXES or not path.is_file():
                continue
            if not path.resolve().is_relative_to(base):
                log.warning("symlink out of the docs folder ignored", extra={"file": str(relative)})
                continue
            found[relative.as_posix()] = path
        return found

    def _item(self, external_id: str, path: Path, data: bytes, modified: float) -> SourceItem:
        folder_label = folder_sensitivity(f"{self.folder}/{external_id}")
        if path.suffix.lower() in PDF_SUFFIXES:
            text, title = read_pdf(data, external_id)
            sensitivity = folder_label
        else:
            meta, body = split_front_matter(data.decode("utf-8-sig", errors="replace"))
            text = markdown_to_text(body)
            title = meta.get("title") or first_heading(body)
            own_label = front_matter_sensitivity(meta, external_id)
            sensitivity = stricter(own_label, folder_label)
            if own_label and folder_label and own_label != folder_label:
                log.warning(
                    "front matter and folder disagree; using the stricter label",
                    extra={"file": external_id, "sensitivity": sensitivity.value},
                )
        return SourceItem(
            external_id=external_id,
            title=title or path.stem,
            text=text,
            updated_at=datetime.fromtimestamp(modified, UTC),
            link=(Path(self.folder) / external_id).as_posix(),
            sensitivity=sensitivity,
        )


# Labels


def folder_sensitivity(path: str) -> Sensitivity | None:
    """The label from folder names in a file's path from the repo root (strictest if several)."""
    labels = [
        Sensitivity(part.lower()) for part in Path(path).parts[:-1] if part.lower() in _LABELS
    ]
    return stricter(*labels) if labels else None


def front_matter_sensitivity(meta: dict[str, str], external_id: str) -> Sensitivity | None:
    if "sensitivity" not in meta:
        return None
    value = meta["sensitivity"].lower()
    if value in _LABELS:
        return Sensitivity(value)
    log.warning(
        "unknown sensitivity in front matter; using restricted", extra={"file": external_id}
    )
    return Sensitivity.RESTRICTED


def stricter(*labels: Sensitivity | None) -> Sensitivity | None:
    known = [label for label in labels if label is not None]
    return max(known, key=SENSITIVITY_RANK.__getitem__) if known else None


# Markdown

_FENCE = re.compile(r"^(?:---|\.\.\.)\s*$")


def split_front_matter(text: str) -> tuple[dict[str, str], str]:
    """Front matter `key: value` pairs (keys lower case) and the body after it.

    Only the simple form the seed docs use: one `key: value` per line, values optionally in
    quotes. Without a closing `---`, the whole text is the body.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text
    for end in range(1, len(lines)):
        if _FENCE.match(lines[end]):
            break
    else:
        return {}, text
    meta: dict[str, str] = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        if not sep or line.lstrip().startswith("#"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        meta[key.strip().lower()] = value.strip()
    return meta, "\n".join(lines[end + 1 :])


_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*?)[ \t]*#*[ \t]*$", re.M)


def first_heading(body: str) -> str | None:
    match = _HEADING.search(body)
    if match is None:
        return None
    return match.group(1).strip() or None


_CODE_FENCE_LINE = re.compile(r"^ {0,3}(```|~~~).*$", re.M)
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_BOLD = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_ITALIC = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_QUOTE = re.compile(r"^ {0,3}> ?", re.M)


def markdown_to_text(body: str) -> str:
    """Markdown reduced to plain text: what a reader sees, without the syntax around it."""
    text = body.replace("\r\n", "\n")
    text = _CODE_FENCE_LINE.sub("", text)
    text = _HEADING.sub(lambda m: m.group(1), text)
    text = _IMAGE.sub(lambda m: m.group(1), text)
    text = _LINK.sub(lambda m: m.group(1), text)
    text = _BOLD.sub(lambda m: m.group(2), text)
    text = _ITALIC.sub(lambda m: m.group(1), text)
    text = _INLINE_CODE.sub(lambda m: m.group(1), text)
    text = _QUOTE.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# PDF


def read_pdf(data: bytes, external_id: str) -> tuple[str, str | None]:
    """The text of every page, and the title from the PDF's metadata. ("", None) if unreadable."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ValueError("encrypted")
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        title = reader.metadata.title if reader.metadata else None
    except Exception as exc:  # noqa: BLE001 - pypdf raises many types; one bad file mustn't stop a run
        log.warning(
            "PDF could not be read; stored without text",
            extra={"file": external_id, "error_type": type(exc).__name__},
        )
        return "", None
    title = " ".join(title.split()) if isinstance(title, str) else None
    return "\n\n".join(page for page in pages if page), title or None


# Cursor


def _read_cursor(cursor: str | None) -> dict[str, str]:
    """What the previous run read: external ID -> SHA-256. Empty (read everything) if unknown."""
    if not cursor:
        return {}
    try:
        data = json.loads(cursor)
    except ValueError:
        return {}
    if not isinstance(data, dict) or data.get("v") != _CURSOR_VERSION:
        return {}
    files = data.get("files")
    if not isinstance(files, dict):
        return {}
    return {k: v for k, v in files.items() if isinstance(k, str) and isinstance(v, str)}
