"""Hybrid statute retriever (LangChain + Chroma + BM25, fused with reciprocal-rank fusion) and the
structural index used by the agent's clause/related-provision tools.

Why hybrid: statutory questions hinge on exact terms ("fixed term", "Internal Complaints
Committee", "fifteen days' wages") that a small sentence-embedding model blurs; BM25 catches
those, the dense model catches paraphrase. RRF needs no score calibration between the two.
"""
from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever
from pydantic import ConfigDict
from rank_bm25 import BM25Okapi

log = logging.getLogger(__name__)

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = set("the of and or to in a an by for be any such as is on at with which this that shall may "
            "under from his her its their it he she has have been not are was were".split())


def tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


class StatuteIndex:
    """In-memory view of every chunk: BM25 model plus structural lookups."""

    def __init__(self, chunks: list[dict]):
        self.by_id: dict[str, dict] = {c["clause_id"]: c for c in chunks}
        self.order = [c["clause_id"] for c in chunks]
        self.by_section: dict[tuple[str, str], list[str]] = defaultdict(list)
        self.referenced_by: dict[tuple[str, str], list[str]] = defaultdict(list)
        for c in chunks:
            self.by_section[(c["doc_id"], c["section"])].append(c["clause_id"])
            for ref in filter(None, (c.get("cross_refs") or "").split(",")):
                self.referenced_by[(c["doc_id"], ref)].append(c["clause_id"])
        self.bm25 = BM25Okapi([tokenize(self._searchable(c)) for c in chunks]) if chunks else None

    @staticmethod
    def _searchable(c: dict) -> str:
        return " ".join([c.get("statute", ""), c.get("chapter_title", ""), c.get("section_title", ""),
                         c.get("label", ""), c.get("body", "")])

    def bm25_top(self, query: str, n: int) -> list[tuple[str, float]]:
        if not self.bm25:
            return []
        scores = self.bm25.get_scores(tokenize(query))
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[:n]
        return [(self.order[i], float(scores[i])) for i in ranked if scores[i] > 0]

    # -------------------------------------------------------------------- structural tools --
    def parse_ref(self, ref: str) -> tuple[str, str] | None:
        m = re.match(r"^([A-Z]+\d{4}):s(\d{1,3}[A-Z]{0,2})", ref.strip())
        return (m.group(1), m.group(2)) if m else None

    def related(self, ref: str, limit: int = 20) -> dict:
        """Everything that can modify the rule at ``ref``: provisos and Explanations in the same
        section, and provisions elsewhere in the same statute that cite this section."""
        key = self.parse_ref(ref)
        if not key:
            return {"ref": ref, "error": "unrecognised reference; expected e.g. CSS2020:s53 or CSS2020:s53(1)"}
        doc_id, sec = key
        same = [self.by_id[i] for i in self.by_section.get(key, [])]
        modifiers = [c for c in same if c["unit_type"] in ("proviso", "explanation")]
        structure = [{"clause_id": c["clause_id"], "label": c["label"], "unit_type": c["unit_type"]} for c in same]
        external = []
        for cid in self.referenced_by.get(key, []):
            c = self.by_id[cid]
            if c["section"] == sec:
                continue
            body = c["body"].lower()
            if re.search(r"notwithstanding|subject to|except|shall not apply|in lieu of|deemed", body):
                external.append(c)
        return {
            "ref": ref, "doc_id": doc_id, "section": sec,
            "section_structure": structure,
            "modifying_units": modifiers[:limit],
            "referring_provisions": external[: max(0, limit - len(modifiers))],
        }

    def section_units(self, doc_id: str, sec: str) -> list[dict]:
        return [self.by_id[i] for i in self.by_section.get((doc_id, sec), [])]


class HybridStatuteRetriever(BaseRetriever):
    """LangChain retriever: dense (Chroma) + sparse (BM25) candidates, fused with RRF, then
    filtered by legal status / statute."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    vectorstore: Any
    index: Any
    embed_query: Any                 # callable(text) -> list[float]  (cache-aware)
    mode: str = "hybrid"
    k: int = 6
    pool: int = 30
    rrf_k: int = 60
    include_repealed: bool = False
    doc_ids: list[str] | None = None

    def _filter(self) -> dict | None:
        conds = []
        if not self.include_repealed:
            conds.append({"status": "in_force"})
        if self.doc_ids:
            conds.append({"doc_id": {"$in": self.doc_ids}})
        if not conds:
            return None
        return conds[0] if len(conds) == 1 else {"$and": conds}

    def _allowed(self, c: dict) -> bool:
        if not self.include_repealed and c["status"] != "in_force":
            return False
        return not self.doc_ids or c["doc_id"] in self.doc_ids

    def _get_relevant_documents(self, query: str, *, run_manager: CallbackManagerForRetrieverRun) -> list[Document]:
        ranks: dict[str, dict] = defaultdict(dict)
        if self.mode in ("hybrid", "dense"):
            vec = self.embed_query(query)
            hits = self.vectorstore.similarity_search_by_vector_with_relevance_scores(
                vec, k=self.pool, filter=self._filter())
            for r, (doc, score) in enumerate(hits, 1):
                ranks[doc.metadata["clause_id"]].update(dense_rank=r, dense_score=round(float(score), 4))
        if self.mode in ("hybrid", "bm25"):
            r = 0
            for cid, score in self.index.bm25_top(query, self.pool * 3):
                if not self._allowed(self.index.by_id[cid]):
                    continue
                r += 1
                ranks[cid].update(bm25_rank=r, bm25_score=round(score, 3))
                if r >= self.pool:
                    break
        fused = []
        for cid, rk in ranks.items():
            score = sum(1.0 / (self.rrf_k + rk[k]) for k in ("dense_rank", "bm25_rank") if k in rk)
            fused.append((score, cid, rk))
        fused.sort(reverse=True)
        out = []
        for score, cid, rk in fused[: self.k]:
            c = self.index.by_id.get(cid)
            if not c:
                continue
            out.append(Document(page_content=c["body"], metadata={**c, "rrf_score": round(score, 5), **rk}))
        return out


def load_chunks(index_dir: str) -> list[dict]:
    p = Path(index_dir) / "chunks.jsonl"
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
