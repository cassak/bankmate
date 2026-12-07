"""Рекурсивный чанкер: режет по абзацам → строкам → предложениям → словам, с перекрытием."""

import re
from dataclasses import dataclass
from itertools import pairwise

from bankmate.rag.parsers import Page

_SEPARATORS = ["\n\n", "\n", ". ", " "]


@dataclass
class Chunk:
    index: int
    page: int | None
    content: str


def _normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace(" ", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _split(text: str, size: int, separators: list[str]) -> list[str]:
    """Делит текст на куски не длиннее size, предпочитая крупные разделители."""
    if len(text) <= size:
        return [text]
    if not separators:
        return [text[i : i + size] for i in range(0, len(text), size)]

    sep, rest = separators[0], separators[1:]
    pieces: list[str] = []
    for part in text.split(sep):
        if len(part) > size:
            pieces.extend(_split(part, size, rest))
        elif part:
            pieces.append(part)

    # склеиваем мелкие куски обратно, пока влезают
    merged: list[str] = []
    buf = ""
    for piece in pieces:
        candidate = f"{buf}{sep}{piece}" if buf else piece
        if len(candidate) <= size:
            buf = candidate
        else:
            if buf:
                merged.append(buf)
            buf = piece
    if buf:
        merged.append(buf)
    return merged


def split_text(text: str, size: int = 1000, overlap: int = 150) -> list[str]:
    if overlap >= size:
        raise ValueError("overlap должен быть меньше size")
    text = _normalize(text)
    if not text:
        return []
    base = _split(text, size - overlap, _SEPARATORS)
    if overlap == 0 or len(base) == 1:
        return [c.strip() for c in base]

    result = [base[0].strip()]
    for prev, cur in pairwise(base):
        tail = prev[-overlap:]
        # не начинаем перекрытие с середины слова
        if " " in tail:
            tail = tail[tail.index(" ") + 1 :]
        result.append(f"{tail} {cur}".strip())
    return result


def chunk_pages(pages: list[Page], size: int = 1000, overlap: int = 150) -> list[Chunk]:
    chunks: list[Chunk] = []
    for page in pages:
        for text in split_text(page.text, size, overlap):
            chunks.append(Chunk(index=len(chunks), page=page.number, content=text))
    return chunks
