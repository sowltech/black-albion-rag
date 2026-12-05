"""Optional vector-store ingestion using ChromaDB.

This module is deliberately import-light: it only imports ``chromadb`` inside
the entrypoint so the rest of the backend continues to work without the
optional dependency installed. Run it manually with::

    python -m backend.app.vector_ingest

Designed for a fully local, source-tier-preserving embedding pass: each
record is flattened into a semantic chunk and stored with ``tier`` metadata
so a downstream retriever can honour the same tier filter as the lexical
retriever in ``retriever.py``.
"""
from __future__ import annotations

import sys
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, List

from .retriever import BlackAlbionRetriever


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = REPO_ROOT / "data" / "raw"
DEFAULT_INDEX_DIR = REPO_ROOT / "data" / "index" / "chroma"
# Do not upsert into the old collection: excluded records would survive.
COLLECTION_NAME = "black_albion_grid_canonical_v2"


def build_chunks(data_dir: Path) -> tuple[List[str], List[Dict[str, Any]], List[str]]:
    """Build chunks using the same corpus and tier projections as lexical search."""
    documents: List[str] = []
    metadatas: List[Dict[str, Any]] = []
    ids: List[str] = []
    seen: set[str] = set()

    for doc in BlackAlbionRetriever(data_dirs=[data_dir], strict_read=True).documents:
        metadata = doc["evidence_view"]
        source_file = Path(doc["source_file"]).name
        record_id = doc["record_id"] or sha256(doc["text"].encode("utf-8")).hexdigest()
        chunk_id = f'{source_file}:{doc["tier"]}:{record_id}'
        if chunk_id in seen:
            raise ValueError(f"Duplicate canonical evidence ID: {chunk_id}")
        seen.add(chunk_id)
        ids.append(chunk_id)
        documents.append(doc["text"])
        metadatas.append({
            "source_file": source_file,
            "tier": doc["tier"],
            "title": str(metadata.get("title") or metadata.get("name") or record_id),
        })
    return documents, metadatas, ids


def ingest(
    data_dir: Path = DEFAULT_DATA_DIR,
    index_dir: Path = DEFAULT_INDEX_DIR,
    collection_name: str = COLLECTION_NAME,
) -> int:
    """Synchronize a dedicated local ChromaDB collection to the canonical corpus.

    Returns the number of records indexed. Raises ``RuntimeError`` with a
    helpful hint if ``chromadb`` is not installed.
    """
    try:
        import chromadb  # type: ignore
        from chromadb.utils import embedding_functions  # type: ignore
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError(
            "chromadb is not installed. Install with: pip install chromadb"
        ) from exc

    documents, metadatas, ids = build_chunks(data_dir)
    if not documents:
        raise ValueError(f"No canonical records under {data_dir}; vector index was not refreshed")

    index_dir.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(index_dir))
    default_ef = embedding_functions.DefaultEmbeddingFunction()
    collection = client.get_or_create_collection(
        name=collection_name,
        embedding_function=default_ef,
    )
    # Only prune after a successful upsert, so embedding failures do not
    # delete records from the last successful snapshot.
    collection.upsert(documents=documents, metadatas=metadatas, ids=ids)
    stale_ids = sorted(set(collection.get(include=[])["ids"]) - set(ids))
    for offset in range(0, len(stale_ids), 1000):
        collection.delete(ids=stale_ids[offset:offset + 1000])
    return len(documents)


def main() -> int:
    count = ingest()
    print(f"[ok] vector_ingest: synchronized {count} records into {DEFAULT_INDEX_DIR}")
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry
    sys.exit(main())
