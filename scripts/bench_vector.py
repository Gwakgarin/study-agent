"""Compare three ways to run the dense half of note search on the SQLD evaluation set.

FAISS exact (in process, the old app), pgvector exact (the app's query) and pgvector HNSW.
Vectors come from eval/.cache, so nothing is paid for; a missing one stops the run.

    python -m scripts.bench_vector                     # local Docker Postgres
    python -m scripts.bench_vector --use-env-database --subject-only  # latency on DATABASE_URL (e.g. Neon)

Only a throwaway schema, recap_bench, is written, and it is dropped at the end.
Needs faiss-cpu (requirements-dev.txt).
"""

import argparse
import hashlib
import json
import statistics
import tempfile
import time
from pathlib import Path

import faiss
import numpy as np
import psycopg
from pgvector.psycopg import register_vector

from eval.run_eval import CORPUS_DIR, QUESTIONS_PATH, load_chunks, load_questions
from src.config import settings
from src.db import EMBEDDING_DIM
from src.hybrid import BM25, fuse
from src.ingest import EMBEDDING_MODEL, embedding_text, normalize
from src.rag_eval import first_hit_rank, hit_rate_at_k, mean_reciprocal_rank

LOCAL_URL = "postgresql://recap:recap@localhost:5544/recap"
CACHE = Path(__file__).resolve().parent.parent / "eval" / ".cache" / "embeddings.json"
SUBJECT = "bench-subject"
POOL = 20
COPIES = 200
WARM_ROUNDS = 3
COLD_SAMPLES = 30

# The app's query (src/search.py): every chunk of the subject with its distance.
EXACT_SQL = "SELECT chunk, embedding <#> %s FROM recap_bench.exact WHERE project_id = %s"
HNSW_SQL = (
    "SELECT chunk, embedding <#> %s FROM recap_bench.hnsw WHERE project_id = %s"
    f" ORDER BY embedding <#> %s LIMIT {POOL}"
)


def cached_vectors(texts: list[str]) -> np.ndarray:
    cache = json.loads(CACHE.read_text())
    keys = [hashlib.sha1(f"{EMBEDDING_MODEL}\n{t}".encode()).hexdigest() for t in texts]
    missing = sum(k not in cache for k in keys)
    if missing:
        raise SystemExit(f"{missing} vectors are not in {CACHE}; run `python -m eval.run_eval` once first")
    return normalize(np.array([cache[k] for k in keys], dtype="float32"))


def connect(url: str) -> psycopg.Connection:
    conn = psycopg.connect(url, autocommit=True, prepare_threshold=None)
    register_vector(conn)
    return conn


def load(conn: psycopg.Connection, vectors: np.ndarray, others: list[np.ndarray]) -> None:
    conn.execute("DROP SCHEMA IF EXISTS recap_bench CASCADE")
    conn.execute("CREATE SCHEMA recap_bench")
    for table in ("exact", "hnsw"):
        conn.execute(
            f"CREATE TABLE recap_bench.{table} (project_id TEXT, chunk INT, embedding public.vector({EMBEDDING_DIM}))"
        )
        with conn.cursor() as cursor:
            with cursor.copy(f"COPY recap_bench.{table} FROM STDIN WITH (FORMAT BINARY)") as copy:
                copy.set_types(["text", "int4", "vector"])
                for name, rows in [(SUBJECT, vectors)] + [(f"other-{i}", v) for i, v in enumerate(others)]:
                    for i, vector in enumerate(rows):
                        copy.write_row((name, i, vector))
    conn.execute("CREATE INDEX exact_project ON recap_bench.exact (project_id)")
    conn.execute("CREATE INDEX hnsw_vector ON recap_bench.hnsw USING hnsw (embedding public.vector_ip_ops)")
    conn.execute("ANALYZE recap_bench.exact")
    conn.execute("ANALYZE recap_bench.hnsw")


def exact_search(conn, query):
    rows = conn.execute(EXACT_SQL, (query, SUBJECT)).fetchall()
    return [i for i, _ in sorted(rows, key=lambda r: (r[1], r[0]))[:POOL]]


def hnsw_search(conn, query):
    return [i for i, _ in conn.execute(HNSW_SQL, (query, SUBJECT, query)).fetchall()]


def hnsw_settings(conn, iterative: str, tuned: bool = False) -> None:
    # Without this the planner reads a table this small sequentially, which is exact search again.
    conn.execute("SET enable_seqscan = off")
    conn.execute(f"SET hnsw.iterative_scan = {iterative}")
    if tuned:
        # Far past the defaults (40, 20000, 1), to see whether settings alone recover the lost rows.
        conn.execute("SET hnsw.ef_search = 1000")
        conn.execute("SET hnsw.max_scan_tuples = 100000")
        conn.execute("SET hnsw.scan_mem_multiplier = 16")


def percentiles(samples: list[float]) -> str:
    cuts = statistics.quantiles(samples, n=100, method="inclusive")
    return f"{cuts[49] * 1000:.2f} / {cuts[94] * 1000:.2f}"


def timed(run, queries, rounds=1) -> list[float]:
    samples = []
    for _ in range(rounds):
        for query in queries:
            started = time.perf_counter()
            run(query)
            samples.append(time.perf_counter() - started)
    return samples


def quality(rankings, questions, chunks, bm25, exact) -> dict:
    dense, hybrid = [], []
    for q, ranking in zip(questions, rankings):
        dense.append(first_hit_rank([chunks[i]["text"] for i in ranking[:5]], q["evidence"]))
        fused = fuse(ranking, bm25.rank(q["question"], POOL), 5)[:5]
        hybrid.append(first_hit_rank([chunks[i]["text"] for i in fused], q["evidence"]))
    wanted = min(POOL, len(chunks))
    return {
        "dense_hit5": hit_rate_at_k(dense, 5),
        "dense_mrr5": mean_reciprocal_rank(dense),
        "hybrid_hit5": hit_rate_at_k(hybrid, 5),
        "rows": statistics.mean(len(r) for r in rankings),
        "recall20": statistics.mean(len(set(r) & set(e)) / wanted for r, e in zip(rankings, exact)),
        "same_top5": sum(r[:5] == e[:5] for r, e in zip(rankings, exact)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--use-env-database", action="store_true", help="measure DATABASE_URL instead of local Docker")
    parser.add_argument(
        "--subject-only", action="store_true", help="skip the shared-table scenarios (little data written)"
    )
    args = parser.parse_args()
    url = LOCAL_URL
    if args.use_env_database:
        # Session settings below need a direct connection, not Neon's transaction pooler.
        url = settings.database_url.get_secret_value().replace("-pooler.", ".")

    chunks = load_chunks(settings.chunk_size, settings.chunk_overlap, CORPUS_DIR)
    questions = [q for q in load_questions(QUESTIONS_PATH) if q["evidence"]]
    vectors = cached_vectors([embedding_text(c) for c in chunks])
    queries = cached_vectors([q["question"] for q in questions])
    bm25 = BM25([embedding_text(c) for c in chunks])

    rng = np.random.default_rng(0)
    noisy = [normalize(vectors + rng.normal(0, 0.01, vectors.shape).astype("float32")) for _ in range(COPIES)]
    scenarios = {
        "subject alone": [],
        f"+{COPIES} identical copies (sample subjects)": [vectors] * COPIES,
        f"+{COPIES} near copies (similar notes)": noisy,
        f"+{COPIES} unrelated subjects (random vectors)": [
            normalize(rng.normal(0, 1, vectors.shape).astype("float32")) for _ in range(COPIES)
        ],
    }

    if args.subject_only:
        scenarios = {"subject alone": []}

    with tempfile.TemporaryDirectory() as folder, connect(url) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        version = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()[0]
        print(f"{len(chunks)} chunks, {len(questions)} answerable questions, pgvector {version}")

        index = faiss.IndexFlatIP(EMBEDDING_DIM)
        index.add(vectors)
        path = str(Path(folder) / "notes.index")
        faiss.write_index(index, path)

        def faiss_search(query, idx=index):
            _, ids = idx.search(query[None, :], min(POOL, len(chunks)))
            return [int(i) for i in ids[0] if i != -1]

        exact = [faiss_search(q) for q in queries]
        warm = timed(faiss_search, queries, WARM_ROUNDS)
        cold = timed(lambda q: faiss_search(q, faiss.read_index(path)), queries[:COLD_SAMPLES])
        print(f"\nFAISS exact (in process): {quality(exact, questions, chunks, bm25, exact)}")
        print(f"  warm p50/p95 ms {percentiles(warm)}, cold {percentiles(cold)}, index file {index_size(path)}")

        try:
            for label, others in scenarios.items():
                load(conn, vectors, others)
                rows = conn.execute("SELECT count(*) FROM recap_bench.exact").fetchone()[0]
                sizes = conn.execute(
                    "SELECT pg_size_pretty(pg_relation_size('recap_bench.exact_project')),"
                    " pg_size_pretty(pg_relation_size('recap_bench.hnsw_vector')),"
                    " pg_size_pretty(pg_table_size('recap_bench.exact'))"
                ).fetchone()
                print(f"\n== {label}: {rows} rows; btree {sizes[0]}, HNSW {sizes[1]}, table {sizes[2]}")
                backends = (
                    ("pgvector exact", exact_search, None, False),
                    ("pgvector HNSW", hnsw_search, "off", False),
                    ("pgvector HNSW + iterative scan", hnsw_search, "relaxed_order", False),
                    ("pgvector HNSW + iterative scan, raised limits", hnsw_search, "relaxed_order", True),
                )
                for name, search, iterative, tuned in backends:
                    with connect(url) as session:
                        if iterative:
                            hnsw_settings(session, iterative, tuned)
                            plan = session.execute("EXPLAIN " + HNSW_SQL, (queries[0], SUBJECT, queries[0]))
                            used = "hnsw_vector" in " ".join(r[0] for r in plan.fetchall())
                        rankings = [search(session, q) for q in queries]
                        warm = timed(lambda q: search(session, q), queries, WARM_ROUNDS)

                    def cold_query(q, search=search, iterative=iterative, tuned=tuned):
                        with connect(url) as fresh:
                            if iterative:
                                hnsw_settings(fresh, iterative, tuned)
                            search(fresh, q)

                    cold = timed(cold_query, queries[:COLD_SAMPLES])
                    print(f"{name}: {quality(rankings, questions, chunks, bm25, exact)}")
                    note = f", uses HNSW index: {used}" if iterative else ""
                    print(f"  warm p50/p95 ms {percentiles(warm)}, cold {percentiles(cold)}{note}")
        finally:
            conn.execute("DROP SCHEMA IF EXISTS recap_bench CASCADE")


def index_size(path: str) -> str:
    return f"{Path(path).stat().st_size / 1024:.0f} kB"


if __name__ == "__main__":
    main()
