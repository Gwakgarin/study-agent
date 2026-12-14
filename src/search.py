"""Search a subject's notes: exact vector search over its chunks, fused with BM25."""

import numpy as np

from src import db
from src.hybrid import BM25, fuse
from src.ingest import EMBEDDING_MODEL, embedding_text, get_client, normalize
from src.reqlog import chunk_id

# Chunk texts and the BM25 index built from them, per subject. Chunk ids change whenever a
# note is written or deleted, which is how a stale entry is noticed.
_cache: dict[str, tuple[list[int], list[dict], BM25]] = {}
# Indexes held in memory only (the evaluation's corpus), searched without the database.
_memory: dict[str, tuple[np.ndarray, list[dict], BM25]] = {}
# How many candidates each ranking contributes before fusion.
POOL = 20


def _bm25(metadata: list[dict]) -> BM25:
    return BM25([embedding_text(m) for m in metadata])


def use_memory_index(project_id: str, vectors: np.ndarray, metadata: list[dict]) -> None:
    """Serve project_id from these normalized vectors instead of the database."""
    _memory[project_id] = (vectors, metadata, _bm25(metadata))


def invalidate(project_id: str) -> None:
    """Drop a subject's cached chunks so the next search reads them again."""
    _cache.pop(project_id, None)


def _load(project_id: str) -> tuple[list[int], list[dict], BM25]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT chunks.id, notes.name, chunks.chunk_index, chunks.section, chunks.text"
            " FROM chunks JOIN notes ON notes.id = chunks.note_id WHERE chunks.project_id = %s",
            (project_id,),
        ).fetchall()
    if not rows:
        raise FileNotFoundError(f"No notes indexed for project {project_id}: upload notes first.")
    # Note name, then position in the note: the order BM25 ties and logged chunk ids rely on.
    rows.sort(key=lambda r: (r[1], r[2]))
    metadata = [{"source": r[1], "chunk_index": r[2], "section": r[3], "text": r[4]} for r in rows]
    _cache[project_id] = ([r[0] for r in rows], metadata, _bm25(metadata))
    return _cache[project_id]


def _distances(project_id: str, vector: np.ndarray) -> dict[int, float]:
    with db.connect() as conn:
        # <#> is the negative inner product.
        rows = conn.execute(
            "SELECT id, embedding <#> %s FROM chunks WHERE project_id = %s", (vector, project_id)
        ).fetchall()
    return {chunk: -distance for chunk, distance in rows}


def search_notes(project_id: str, query: str, k: int = 5, trace=None) -> list[dict]:
    memory = _memory.get(project_id)
    # Checked before embedding, so a subject without notes costs nothing.
    cached = None if memory else _cache.get(project_id) or _load(project_id)

    response = get_client().embeddings.create(model=EMBEDDING_MODEL, input=[query])
    if trace is not None:
        trace.add_usage("embedding", EMBEDDING_MODEL, getattr(response, "usage", None))
    vector = normalize(np.array([response.data[0].embedding], dtype="float32"))[0]

    if memory:
        vectors, metadata, bm25 = memory
        scores = (vectors @ vector).tolist()
    else:
        ids, metadata, bm25 = cached
        by_id = _distances(project_id, vector)
        if by_id.keys() != set(ids):
            ids, metadata, bm25 = _load(project_id)
            by_id = _distances(project_id, vector)
        scores = [by_id.get(i, -1.0) for i in ids]

    dense_ranking = sorted(range(len(metadata)), key=lambda i: (-scores[i], i))[: max(POOL, k)]
    fused = fuse(dense_ranking, bm25.rank(query, POOL), k)[:k]

    results, logged = [], []
    for idx in fused:
        entry = metadata[idx]
        results.append(
            {
                "source": entry["source"],
                "section": entry.get("section", ""),
                "text": entry["text"],
                # Cosine similarity: callers read it as "how close is this chunk".
                "score": float(scores[idx]),
            }
        )
        # The id goes to the request log only; the model sees the same fields as before.
        logged.append({"id": chunk_id(entry["source"], idx, entry["text"]), "score": round(results[-1]["score"], 4)})
    if trace is not None:
        trace.add_search(query, logged)
    return results
