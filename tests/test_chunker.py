from itertools import pairwise

import pytest

from bankmate.rag.chunker import chunk_pages, split_text
from bankmate.rag.parsers import Page


def test_short_text_is_single_chunk():
    assert split_text("Короткий текст.", size=100, overlap=10) == ["Короткий текст."]


def test_empty_text_gives_no_chunks():
    assert split_text("   \n\n  ", size=100, overlap=10) == []


def test_chunks_respect_size_limit():
    text = "\n\n".join(f"Абзац {i}. " + "слово " * 40 for i in range(30))
    chunks = split_text(text, size=300, overlap=50)
    assert len(chunks) > 1
    assert all(len(c) <= 300 for c in chunks)


def test_overlap_carries_tail_of_previous_chunk():
    text = " ".join(f"w{i}" for i in range(500))
    chunks = split_text(text, size=200, overlap=40)
    for prev, cur in pairwise(chunks):
        first_word = cur.split()[0]
        assert first_word in prev.split()


def test_no_text_is_lost():
    words = [f"w{i}" for i in range(1000)]
    chunks = split_text(" ".join(words), size=150, overlap=0)
    assert " ".join(chunks).split() == words


def test_long_word_is_hard_split():
    chunks = split_text("x" * 1000, size=300, overlap=0)
    assert "".join(chunks) == "x" * 1000


def test_overlap_must_be_smaller_than_size():
    with pytest.raises(ValueError):
        split_text("abc", size=10, overlap=10)


def test_chunk_pages_keeps_page_numbers_and_global_index():
    pages = [Page(1, "a " * 200), Page(2, "b " * 200)]
    chunks = chunk_pages(pages, size=150, overlap=20)
    assert [c.index for c in chunks] == list(range(len(chunks)))
    assert {c.page for c in chunks} == {1, 2}
    assert all("b" not in c.content for c in chunks if c.page == 1)
