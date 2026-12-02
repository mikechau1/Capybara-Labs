"""Splitting a document's text into chunks for search. Card M2-04 owns this file.

Each chunk is embedded on its own, so it has to fit the embedding model's input (254 word
pieces, card M2-03) and should be short enough to be about one thing: at most MAX_WORDS words.
What gets embedded is the document title plus the chunk (`embedding_input`), so a chunk like
"It is on hold until the bank accepts v03" is still found by a question about vendor payments.
The stored chunk text is the chunk alone; the title is shown separately.

How text is split, keeping the biggest pieces that fit:
1. paragraphs (separated by blank lines), packed together while they fit;
2. a paragraph too long for one chunk: its lines (list items, table rows);
3. a line too long: its sentences;
4. a sentence too long: its words;
5. a single word too long (a hash, base64): by characters.

The result depends only on the text, title and token counter: the same input always gives the
same chunks, so an unchanged document never needs re-embedding. There is no overlap between
chunks; connectors that need it (Discord threads, card M4-09) build overlapping items themselves.
"""

import re
from collections.abc import Callable

from app.shared.embeddings import MAX_INPUT_TOKENS

# Under the model's ~190-word input limit, and inside the 100-200 words it works best with.
MAX_WORDS = 180
# The title is cut to this many word pieces before it is put in front of each chunk, so a very
# long title can't crowd out the chunk itself.
MAX_TITLE_TOKENS = 32

TokenCounter = Callable[[str], int]

_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n+")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def embedding_input(title: str, chunk: str) -> str:
    """The text actually embedded for one chunk: its (shortened) title, a blank line, the chunk."""
    return f"{title}\n\n{chunk}" if title else chunk


def title_prefix(title: str, count_tokens: TokenCounter) -> str:
    """The title, cut at a word boundary to at most MAX_TITLE_TOKENS word pieces."""
    words = title.split()
    while words and count_tokens(" ".join(words)) > MAX_TITLE_TOKENS:
        words.pop()
    if not words and title.strip():
        return _cut_to_tokens(title.strip(), count_tokens, MAX_TITLE_TOKENS)[0]
    return " ".join(words)


def chunk_document(title: str, text: str, count_tokens: TokenCounter) -> tuple[str, list[str]]:
    """The title prefix to embed with every chunk, and the chunks of `text` (none if blank)."""
    prefix = title_prefix(title, count_tokens)
    budget = MAX_INPUT_TOKENS - (count_tokens(prefix) + 2 if prefix else 0)
    return prefix, split_text(text, count_tokens, budget)


def split_text(text: str, count_tokens: TokenCounter, budget: int = MAX_INPUT_TOKENS) -> list[str]:
    """Chunks of at most `budget` word pieces and MAX_WORDS words each, in reading order."""
    if budget < 1:
        raise ValueError("the token budget must be at least 1")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    fits = _Fits(count_tokens, budget)
    pieces: list[tuple[str, str]] = []
    for paragraph in _PARAGRAPH_BREAK.split(text):
        if paragraph.strip():
            pieces.extend(_pieces(paragraph.strip(), fits, "\n\n"))
    return _pack(pieces, fits)


class _Fits:
    """Whether a piece of text fits in one chunk. Token counts are cached per piece."""

    def __init__(self, count_tokens: TokenCounter, budget: int) -> None:
        self.count_tokens = count_tokens
        self.budget = budget
        self._cache: dict[str, int] = {}

    def tokens(self, piece: str) -> int:
        if piece not in self._cache:
            self._cache[piece] = self.count_tokens(piece)
        return self._cache[piece]

    def __call__(self, piece: str) -> bool:
        return len(piece.split()) <= MAX_WORDS and self.tokens(piece) <= self.budget


def _pieces(text: str, fits: "_Fits", sep: str) -> list[tuple[str, str]]:
    """Split `text` into pieces that each fit, at the coarsest boundary that works.

    Each piece comes with the separator that goes before it when pieces are joined back up:
    `sep` for the first, then a newline between lines, a space between sentences and words, and
    nothing between the parts of a word that had to be cut.
    """
    if fits(text):
        return [(sep, text)]
    for parts, inner in (
        ([line.strip() for line in text.split("\n") if line.strip()], "\n"),
        ([s for s in _SENTENCE_END.split(text) if s], " "),
        (text.split(), " "),
    ):
        if len(parts) > 1:
            out: list[tuple[str, str]] = []
            for index, part in enumerate(parts):
                out.extend(_pieces(part, fits, sep if index == 0 else inner))
            return out
    cut = _cut_to_tokens(text, fits.count_tokens, fits.budget)
    return [(sep if index == 0 else "", part) for index, part in enumerate(cut)]


def _cut_to_tokens(word: str, count_tokens: TokenCounter, budget: int) -> list[str]:
    """Cut one unbroken run of characters into parts of at most `budget` word pieces."""
    parts: list[str] = []
    rest = word
    while rest:
        if count_tokens(rest) <= budget:
            parts.append(rest)
            break
        # Longest prefix that fits, by binary search on its length.
        low, high = 1, len(rest)
        while low < high:
            middle = (low + high + 1) // 2
            if count_tokens(rest[:middle]) <= budget:
                low = middle
            else:
                high = middle - 1
        parts.append(rest[:low])
        rest = rest[low:]
    return parts


def _pack(pieces: list[tuple[str, str]], fits: "_Fits") -> list[str]:
    """Join consecutive pieces into chunks while the result still fits.

    Every candidate chunk is measured as a whole, so the limits hold exactly, not by estimate.
    """
    chunks: list[str] = []
    current = ""
    for sep, piece in pieces:
        joined = f"{current}{sep}{piece}" if current else piece
        if fits(joined):
            current = joined
        else:
            chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return chunks
