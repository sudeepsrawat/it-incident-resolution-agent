"""Runbook knowledge base: markdown chunking, embedding and hybrid retrieval.

Retrieval fuses dense (embedding) and sparse (Postgres full-text) rankings with
Reciprocal Rank Fusion, which is robust for small corpora and short alerts.
"""
from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
from typing import Protocol

from incident_agent.persistence.repository import Repository


class Embedder(Protocol):
    async def aembed_documents(self, texts: list[str]) -> list[list[float]]: ...
    async def aembed_query(self, text: str) -> list[float]: ...


class HashEmbedder:
    """Deterministic bag-of-words embedder for tests/offline use (no model needed)."""

    def __init__(self, dim: int = 256):
        self.dim = dim

    def _embed(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        for tok in re.findall(r"[a-z0-9_]+", text.lower()):
            h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
            v[h % self.dim] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    async def aembed_query(self, text: str) -> list[float]:
        return self._embed(text)


def chunk_markdown(doc_id: str, text: str) -> list[dict]:
    """Split a runbook on '## ' headings; each chunk carries the doc title for context."""
    lines = text.strip().splitlines()
    title = lines[0].lstrip("# ").strip() if lines and lines[0].startswith("#") else doc_id
    chunks, section, buf = [], "Overview", []
    for line in lines[1:]:
        if line.startswith("## "):
            if "".join(buf).strip():
                chunks.append({"doc_id": doc_id, "title": title, "section": section, "content": "\n".join(buf).strip()})
            section, buf = line[3:].strip(), []
        else:
            buf.append(line)
    if "".join(buf).strip():
        chunks.append({"doc_id": doc_id, "title": title, "section": section, "content": "\n".join(buf).strip()})
    return chunks


async def index_runbooks(repo: Repository, embedder: Embedder, runbooks_dir: Path) -> int:
    chunks: list[dict] = []
    for path in sorted(runbooks_dir.glob("*.md")):
        chunks.extend(chunk_markdown(path.stem, path.read_text(encoding="utf-8")))
    if not chunks:
        return 0
    vectors = await embedder.aembed_documents(
        [f"{c['title']} - {c['section']}\n{c['content']}" for c in chunks])
    for c, v in zip(chunks, vectors):
        c["embedding"] = v
    return await repo.upsert_runbook_chunks(chunks)


async def hybrid_search(repo: Repository, embedder: Embedder, query: str, k: int = 4, rrf_k: int = 60) -> list[dict]:
    dense = await repo.runbook_vector_search(await embedder.aembed_query(query), k * 3)
    sparse = await repo.runbook_keyword_search(query, k * 3)
    scores: dict[tuple, float] = {}
    docs: dict[tuple, dict] = {}
    for ranking in (dense, sparse):
        for rank, r in enumerate(ranking):
            key = (r["doc_id"], r["section"])
            scores[key] = scores.get(key, 0.0) + 1.0 / (rrf_k + rank + 1)
            docs[key] = r
    best = sorted(scores, key=lambda key: -scores[key])[:k]
    return [{"doc_id": docs[key]["doc_id"], "title": docs[key]["title"], "section": docs[key]["section"],
             "content": docs[key]["content"], "score": round(scores[key], 4)} for key in best]
