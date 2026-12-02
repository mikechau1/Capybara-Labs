"""Card M2-04: splitting document text into chunks. No database needed."""

import pytest

from app.modules.sources.chunking import (
    MAX_TITLE_TOKENS,
    MAX_WORDS,
    chunk_document,
    embedding_input,
    split_text,
    title_prefix,
)
from app.shared.embeddings import MAX_INPUT_TOKENS, FakeEmbedder

count = FakeEmbedder().count_tokens


def _sentence(n: int) -> str:
    return f"Invoice batch {n} for the vendor payment run is waiting on finance approval."


def _paragraph(start: int, sentences: int) -> str:
    return " ".join(_sentence(n) for n in range(start, start + sentences))


def _assert_fits(chunks: list[str], budget: int = MAX_INPUT_TOKENS) -> None:
    for chunk in chunks:
        assert chunk == chunk.strip() and chunk
        assert len(chunk.split()) <= MAX_WORDS
        assert count(chunk) <= budget


def test_blank_text_has_no_chunks():
    assert split_text("", count) == []
    assert split_text(" \n\n\t ", count) == []


def test_short_text_is_one_chunk():
    assert split_text("  Q4 vendor payments are on hold.  \n", count) == [
        "Q4 vendor payments are on hold."
    ]


def test_short_paragraphs_are_packed_together_with_their_breaks_kept():
    text = "First paragraph.\n\nSecond paragraph.\n\n\n  Third paragraph."
    assert split_text(text, count) == ["First paragraph.\n\nSecond paragraph.\n\nThird paragraph."]


def test_windows_line_endings_are_normalised():
    assert split_text("One.\r\n\r\nTwo.\rThree.", count) == ["One.\n\nTwo.\nThree."]


def test_long_text_is_split_into_chunks_that_fit_without_losing_a_word():
    text = "\n\n".join(_paragraph(n * 10, 10) for n in range(8))  # ~1,000 words
    chunks = split_text(text, count)
    assert len(chunks) > 1
    _assert_fits(chunks)
    assert " ".join(chunks).split() == text.split()


def test_paragraphs_are_not_split_when_each_fits_on_its_own():
    first, second = _paragraph(0, 7), _paragraph(100, 7)  # ~90 words each, too big together
    assert len((first + " " + second).split()) > MAX_WORDS
    assert split_text(f"{first}\n\n{second}", count) == [first, second]


def test_a_long_paragraph_is_split_at_sentence_ends():
    paragraph = _paragraph(0, 40)  # one paragraph, ~520 words
    chunks = split_text(paragraph, count)
    assert len(chunks) > 1
    _assert_fits(chunks)
    assert all(chunk.endswith(".") for chunk in chunks)
    assert " ".join(chunks) == paragraph


def test_a_long_list_is_split_between_its_lines():
    lines = [f"- ENG-{n}: migrate the payment export job to pain.001 v03" for n in range(60)]
    chunks = split_text("\n".join(lines), count)
    assert len(chunks) > 1
    _assert_fits(chunks)
    assert [line for chunk in chunks for line in chunk.split("\n")] == lines


def test_a_sentence_too_long_for_one_chunk_is_split_between_words():
    sentence = " ".join(f"word{n}" for n in range(400))  # no punctuation at all
    chunks = split_text(sentence, count)
    assert len(chunks) > 1
    _assert_fits(chunks)
    assert " ".join(chunks) == sentence


def test_one_huge_word_is_cut_by_characters():
    blob = "a1b2c3d4" * 300  # 2,400 characters, no spaces: a hash or base64 dump
    chunks = split_text(f"Checksum: {blob} end.", count)
    _assert_fits(chunks)
    assert "".join(chunks).replace(" ", "") == f"Checksum:{blob}end."


def test_the_word_limit_holds_even_when_tokens_are_cheap():
    # The real tokenizer often counts plain English at about one piece per word, so the word
    # limit, not the token budget, is what keeps those chunks short.
    one_per_word = lambda piece: len(piece.split())  # noqa: E731
    text = "\n\n".join(_paragraph(n * 10, 10) for n in range(4))
    chunks = split_text(text, one_per_word, budget=1000)
    assert len(chunks) > 1
    assert all(len(chunk.split()) <= MAX_WORDS for chunk in chunks)
    assert " ".join(chunks).split() == text.split()


def test_the_same_text_always_gives_the_same_chunks():
    text = "\n\n".join(_paragraph(n * 10, 10) for n in range(5))
    assert split_text(text, count) == split_text(text, count)


def test_a_budget_below_one_is_refused():
    with pytest.raises(ValueError):
        split_text("text", count, budget=0)


def test_a_long_title_is_cut_at_a_word_boundary():
    title = " ".join(["Quarterly vendor payment reconciliation"] * 20)
    prefix = title_prefix(title, count)
    assert count(prefix) <= MAX_TITLE_TOKENS
    assert title.startswith(prefix) and prefix
    assert title_prefix("Short title", count) == "Short title"
    assert title_prefix("", count) == ""


def test_title_plus_chunk_always_fits_the_model():
    title = " ".join(["Quarterly vendor payment reconciliation"] * 20)
    text = "\n\n".join(_paragraph(n * 10, 10) for n in range(6))
    prefix, chunks = chunk_document(title, text, count)
    assert len(chunks) > 1
    for chunk in chunks:
        assert count(embedding_input(prefix, chunk)) <= MAX_INPUT_TOKENS
        assert embedding_input(prefix, chunk) == f"{prefix}\n\n{chunk}"
    assert embedding_input("", "only text") == "only text"
