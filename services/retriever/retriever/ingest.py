"""Idempotent corpus pipeline: read -> parse -> chunk -> embed -> index (D2, L1).

    python -m retriever.ingest build            # incremental; a no-op when nothing changed
    python -m retriever.ingest build --force    # re-embed everything
    python -m retriever.ingest reembed --doc PGA1972   # re-embed one document only
    python -m retriever.ingest status           # print the freshness record

Idempotency: each chunk id is its clause_id, and its metadata records a content hash and the
embedding model. A build embeds only chunks that are new or whose content/model changed, and
deletes chunks that no longer exist - so re-embedding never requires rebuilding the whole
index. Every build writes a freshness record (index_meta.json) that the retriever serves as
Prometheus metrics: when the index was built, from which document versions, how many chunks,
and the pipeline throughput.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from cdesk.logging import setup_logging
from retriever.chunking import build_chunks
from retriever.settings import get_settings

log = logging.getLogger("ingest")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def read_pdf(path: Path) -> list[str]:
    import pymupdf

    with pymupdf.open(path) as doc:
        pages = [p.get_text() for p in doc]
    if sum(len(p.strip()) for p in pages) < 200:
        raise RuntimeError(f"{path.name} has no usable text layer; OCR it first (see README, 'Corpus')")
    return pages


def load_manifest(corpus_dir: Path) -> dict:
    return yaml.safe_load((corpus_dir / "manifest.yaml").read_text(encoding="utf-8"))


def open_store(settings):
    from langchain_chroma import Chroma
    from langchain_huggingface import HuggingFaceEmbeddings

    emb = HuggingFaceEmbeddings(model_name=settings.embedding_model,
                                model_kwargs={"device": settings.embedding_device},
                                encode_kwargs={"normalize_embeddings": True,
                                               "batch_size": settings.embedding_batch_size})
    store = Chroma(collection_name=settings.collection, embedding_function=emb,
                   persist_directory=str(Path(settings.index_dir) / "chroma"),
                   collection_metadata={"hnsw:space": "cosine"})
    return store, emb


def build(force: bool = False, only_doc: str | None = None) -> dict:
    s = get_settings()
    corpus = Path(s.corpus_dir)
    manifest = load_manifest(corpus)
    Path(s.index_dir).mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()

    all_chunks: list[dict] = []
    doc_versions = []
    for doc in manifest["documents"]:
        path = corpus / doc["file"]
        sha = _sha256(path)
        if doc.get("sha256") and sha != doc["sha256"]:
            raise RuntimeError(f"{doc['doc_id']}: file hash {sha[:12]} != manifest {doc['sha256'][:12]} "
                               "(update the manifest deliberately when a new version is added)")
        chunks = build_chunks(doc, read_pdf(path))
        for c in chunks:
            c["metadata"]["embed_model"] = s.embedding_model
            c["metadata"]["doc_sha"] = sha[:16]
        all_chunks.extend(chunks)
        doc_versions.append({"doc_id": doc["doc_id"], "sha256": sha, "status": doc["status"],
                             "chunks": len(chunks)})
        log.info("parsed", extra={"doc_id": doc["doc_id"], "chunks": len(chunks)})
    t_parse = time.perf_counter() - t0

    store, _ = open_store(s)
    coll = store._collection
    existing = coll.get(include=["metadatas"])
    have = {i: m for i, m in zip(existing["ids"], existing["metadatas"])}
    wanted = {c["id"]: c for c in all_chunks}

    to_embed = []
    for cid, c in wanted.items():
        m = have.get(cid)
        stale = (m is None or m.get("content_hash") != c["metadata"]["content_hash"]
                 or m.get("embed_model") != s.embedding_model)
        forced = force and (only_doc is None or c["metadata"]["doc_id"] == only_doc)
        if stale or forced:
            to_embed.append(c)
    to_delete = [i for i in have if i not in wanted]

    t1 = time.perf_counter()
    if to_delete:
        coll.delete(ids=to_delete)
    B = 128
    for i in range(0, len(to_embed), B):
        batch = to_embed[i:i + B]
        store.add_texts(texts=[c["content"] for c in batch], metadatas=[c["metadata"] for c in batch],
                        ids=[c["id"] for c in batch])
        log.info("embedded batch", extra={"done": i + len(batch), "total": len(to_embed)})
    t_embed = time.perf_counter() - t1
    total = time.perf_counter() - t0

    index_version = hashlib.sha256(
        ("|".join(sorted(f"{c['id']}:{c['metadata']['content_hash']}" for c in all_chunks))
         + s.embedding_model).encode()).hexdigest()[:16]
    meta = {
        "index_version": index_version,
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "built_at_epoch": time.time(),
        "embedding_model": s.embedding_model,
        "collection": s.collection,
        "documents": doc_versions,
        "chunks_total": len(all_chunks),
        "chunks_embedded": len(to_embed),
        "chunks_deleted": len(to_delete),
        "chunks_unchanged": len(all_chunks) - len(to_embed),
        "parse_seconds": round(t_parse, 3),
        "embed_seconds": round(t_embed, 3),
        "total_seconds": round(total, 3),
        "throughput_chunks_per_s": round(len(to_embed) / t_embed, 2) if to_embed and t_embed > 0 else None,
        "parse_throughput_chunks_per_s": round(len(all_chunks) / t_parse, 2) if t_parse > 0 else None,
    }
    # an incremental no-op build has no embedding throughput; keep the last measured one
    prev_p = Path(s.index_dir) / "index_meta.json"
    if meta["throughput_chunks_per_s"] is None and prev_p.exists():
        prev = json.loads(prev_p.read_text())
        meta["throughput_chunks_per_s"] = prev.get("throughput_chunks_per_s")
        meta["last_full_embed"] = prev.get("last_full_embed")
    elif to_embed:
        meta["last_full_embed"] = {"at": meta["built_at"], "chunks": len(to_embed), "embed_seconds": meta["embed_seconds"]}
    (Path(s.index_dir) / "index_meta.json").write_text(json.dumps(meta, indent=2))
    # A plain-JSON copy of the chunk table: lets the API/verifier/eval resolve clause ids and lets
    # a reviewer inspect exactly what was indexed.
    (Path(s.index_dir) / "chunks.jsonl").write_text(
        "\n".join(json.dumps({"id": c["id"], **c["metadata"]}) for c in all_chunks), encoding="utf-8")
    log.info("index built", extra=meta)
    return meta


def status() -> dict:
    p = Path(get_settings().index_dir) / "index_meta.json"
    return json.loads(p.read_text()) if p.exists() else {"index": "missing"}


def main(argv=None) -> int:
    s = get_settings()
    setup_logging("ingest", s.log_level)
    ap = argparse.ArgumentParser(prog="retriever.ingest")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--force", action="store_true")
    r = sub.add_parser("reembed")
    r.add_argument("--doc", required=True)
    sub.add_parser("status")
    a = ap.parse_args(argv)
    if a.cmd == "build":
        out = build(force=a.force)
    elif a.cmd == "reembed":
        out = build(force=True, only_doc=a.doc)
    else:
        out = status()
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
