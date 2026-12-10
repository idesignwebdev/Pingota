"""Starter knowledge search without external embeddings.

The guide is split into sections. Each section gets a local hashed bag-of-words
vector, so ranking is deterministic and works offline. Keyword overlap is added
to the cosine score, which keeps exact product words (for example "voucher")
above loosely related sections.
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.core.cache import cache

from apps.assistant import client

log = logging.getLogger(__name__)

DIMENSIONS = 192
STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "do", "does",
    "for", "from", "has", "have", "how", "i", "if", "in", "is", "it", "its",
    "me", "my", "not", "of", "on", "or", "our", "so", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "to", "was", "we", "what",
    "when", "where", "which", "who", "why", "will", "with", "you", "your",
}
WORD_RE = re.compile(r"[a-z0-9][a-z0-9'_-]*")


@dataclass(frozen=True)
class Section:
    title: str
    body: str
    tokens: frozenset[str]
    vector: tuple[float, ...]


def _tokens(text: str) -> list[str]:
    return [
        word
        for word in WORD_RE.findall((text or "").lower())
        if len(word) > 2 and word not in STOPWORDS
    ]


def _vector(tokens: list[str]) -> tuple[float, ...]:
    values = [0.0] * DIMENSIONS
    for token in tokens:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        number = int.from_bytes(digest, "big")
        index = number % DIMENSIONS
        sign = 1.0 if (number >> 9) & 1 else -1.0
        values[index] += sign
    length = math.sqrt(sum(value * value for value in values)) or 1.0
    return tuple(value / length for value in values)


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    return sum(a * b for a, b in zip(left, right))


@lru_cache(maxsize=4)
def sections(guide: str = "starter") -> tuple[Section, ...]:
    name = guide if guide in {"starter", "public"} else "starter"
    path = Path(__file__).resolve().parent / "knowledge" / f"{name}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ()
    result: list[Section] = []
    title = ""
    body: list[str] = []

    def flush() -> None:
        if not title:
            return
        joined = "\n".join(body).strip()
        tokens = _tokens(f"{title} {joined}")
        result.append(
            Section(
                title=title,
                body=joined,
                tokens=frozenset(tokens),
                vector=_vector(tokens),
            )
        )

    for line in text.splitlines():
        if line.startswith("## "):
            flush()
            title = line[3:].strip()
            body = []
        elif title:
            body.append(line)
    flush()
    return tuple(result)


def _keyword_search(query: str, limit: int, guide: str = "starter") -> list[dict]:
    words = _tokens(query)
    if not words:
        return []
    query_tokens = frozenset(words)
    query_vector = _vector(words)
    scored: list[tuple[float, Section]] = []
    for section in sections(guide):
        cosine = max(0.0, _cosine(query_vector, section.vector))
        overlap = len(query_tokens & section.tokens) / max(1, len(query_tokens))
        title_overlap = len(query_tokens & frozenset(_tokens(section.title)))
        score = (0.65 * cosine) + (0.35 * overlap) + (0.15 * min(1.0, title_overlap / 2))
        if score >= 0.12:
            scored.append((score, section))
    scored.sort(key=lambda row: row[0], reverse=True)
    return [
        {"title": section.title, "body": section.body, "score": round(score, 3)}
        for score, section in scored[: max(1, limit)]
    ]


def _embedding_key(guide: str) -> str:
    model = (getattr(settings, "AI_EMBEDDINGS_MODEL", "auto") or "auto").strip()
    texts = "\n\0\n".join(
        f"{section.title}\n{section.body}" for section in sections(guide)
    )
    try:
        endpoint = client.embeddings_endpoint()
    except Exception:  # noqa: BLE001 - a missing URL only disables the cache
        endpoint = ""
    digest = hashlib.sha256(f"{endpoint}\0{model}\0{texts}".encode("utf-8")).hexdigest()
    return f"assistant:guide-embeddings:{digest}"


def _guide_vectors(guide: str) -> list[list[float]]:
    key = _embedding_key(guide)
    cached = cache.get(key)
    if isinstance(cached, list) and len(cached) == len(sections(guide)):
        return cached
    texts = [f"{section.title}\n{section.body}" for section in sections(guide)]
    vectors = client.embed(texts)
    cache.set(key, vectors, 60 * 60 * 24 * 7)
    return vectors


def _cosine_float(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm_left = math.sqrt(sum(a * a for a in left))
    norm_right = math.sqrt(sum(b * b for b in right))
    if not norm_left or not norm_right:
        return 0.0
    return dot / (norm_left * norm_right)


def _embedding_search(query: str, limit: int, guide: str = "starter") -> list[dict]:
    rows = sections(guide)
    if not rows:
        return []
    vectors = _guide_vectors(guide)
    query_vector = client.embed([query])[0]
    words = frozenset(_tokens(query))
    scored: list[tuple[float, Section]] = []
    for section, vector in zip(rows, vectors):
        semantic = max(0.0, _cosine_float(query_vector, vector))
        overlap = len(words & section.tokens) / max(1, len(words))
        score = (0.75 * semantic) + (0.25 * overlap)
        if score >= 0.15:
            scored.append((score, section))
    scored.sort(key=lambda row: row[0], reverse=True)
    return [
        {"title": section.title, "body": section.body, "score": round(score, 3)}
        for score, section in scored[: max(1, limit)]
    ]


def search(query: str, limit: int = 3, guide: str = "starter") -> list[dict]:
    """Return the guide sections most relevant to ``query``.

    Embeddings are used when enabled. Any endpoint problem falls back to the
    deterministic keyword ranker, so a gateway outage never blocks chat or
    leaks an error to the operator.
    """
    if getattr(settings, "AI_EMBEDDINGS_ENABLED", False):
        try:
            results = _embedding_search(query, limit, guide)
            if results:
                return results
        except Exception as exc:  # noqa: BLE001 - retrieval must not break chat
            log.warning(
                "Guide embeddings unavailable, using keyword search: %s",
                type(exc).__name__,
            )
    return _keyword_search(query, limit, guide)

