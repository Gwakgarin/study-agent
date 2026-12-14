import numpy as np
import pytest

from src import db, notes, search
from src.ingest import normalize
from tests.conftest import pad


def _build_fake_index(project_id, vectors, metadata):
    """Write notes and chunks with chosen vectors straight into the database."""
    arr = normalize(np.array([pad(v) for v in vectors], dtype="float32"))
    with db.connect() as conn:
        conn.execute("INSERT INTO projects (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (project_id, "t"))
        for vector, m in zip(arr, metadata):
            note_id = conn.execute(
                "INSERT INTO notes (project_id, name, content) VALUES (%s, %s, ''::bytea)"
                " ON CONFLICT (project_id, name) DO UPDATE SET name = excluded.name RETURNING id",
                (project_id, m["source"]),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO chunks (note_id, project_id, chunk_index, text, embedding_key, embedding)"
                " VALUES (%s, %s, %s, %s, '', %s)",
                (note_id, project_id, m["chunk_index"], m["text"], vector),
            )


def test_search_notes_returns_closest_match_first(monkeypatch, fake_openai_factory):
    metadata = [
        {"source": "a.md", "chunk_index": 0, "text": "faiss는 유사도 검색 라이브러리다"},
        {"source": "b.md", "chunk_index": 0, "text": "rag는 검색 증강 생성이다"},
    ]
    _build_fake_index("p1", [[1.0, 0.0], [0.0, 1.0]], metadata)

    fake_client = fake_openai_factory(vectors_by_text={"faiss가 뭐야": [1.0, 0.0]})
    monkeypatch.setattr(search, "get_client", lambda: fake_client)

    results = search.search_notes("p1", "faiss가 뭐야", k=2)

    assert len(results) == 2
    assert results[0]["source"] == "a.md"
    assert results[0]["score"] == pytest.approx(1.0)
    assert results[1]["source"] == "b.md"


def test_search_notes_respects_k(monkeypatch, fake_openai_factory):
    metadata = [
        {"source": f"{i}.md", "chunk_index": 0, "text": f"note {i}"} for i in range(3)
    ]
    _build_fake_index("p1", [[1.0, 0.0], [0.9, 0.1], [0.0, 1.0]], metadata)

    fake_client = fake_openai_factory(vectors_by_text={"q": [1.0, 0.0]})
    monkeypatch.setattr(search, "get_client", lambda: fake_client)

    results = search.search_notes("p1", "q", k=1)

    assert len(results) == 1


def test_search_notes_raises_when_index_missing(monkeypatch):

    with pytest.raises(FileNotFoundError):
        search.search_notes("does-not-exist", "anything")


def test_search_notes_is_isolated_per_project(monkeypatch, fake_openai_factory):
    _build_fake_index("p1", [[1.0, 0.0]], [{"source": "p1.md", "chunk_index": 0, "text": "p1 note"}])
    _build_fake_index("p2", [[1.0, 0.0]], [{"source": "p2.md", "chunk_index": 0, "text": "p2 note"}])

    fake_client = fake_openai_factory(vectors_by_text={"q": [1.0, 0.0]})
    monkeypatch.setattr(search, "get_client", lambda: fake_client)

    assert search.search_notes("p1", "q")[0]["source"] == "p1.md"
    assert search.search_notes("p2", "q")[0]["source"] == "p2.md"


def test_invalidate_forces_reload(monkeypatch, fake_openai_factory):
    _build_fake_index("p1", [[1.0, 0.0]], [{"source": "old.md", "chunk_index": 0, "text": "old"}])

    fake_client = fake_openai_factory(vectors_by_text={"q": [1.0, 0.0]})
    monkeypatch.setattr(search, "get_client", lambda: fake_client)

    search.search_notes("p1", "q")
    assert "p1" in search._cache

    search.invalidate("p1")

    assert "p1" not in search._cache


def test_search_notes_surfaces_an_exact_term_the_embedding_ranks_low(monkeypatch, fake_openai_factory):
    metadata = [
        {"source": "a.md", "chunk_index": 0, "text": "윈도우 함수는 행 사이의 관계를 계산한다"},
        {"source": "b.md", "chunk_index": 0, "text": "집계 함수는 여러 행을 하나로 묶는다"},
        {"source": "c.md", "chunk_index": 0, "text": "NTILE 은 행을 N개 그룹으로 나눈다"},
    ]
    # The query vector sits right on a.md and b.md and far from c.md.
    _build_fake_index("p1", [[1.0, 0.0], [0.9, 0.1], [0.0, 1.0]], metadata)
    monkeypatch.setattr(search, "get_client", lambda: fake_openai_factory(vectors_by_text={"NTILE": [1.0, 0.0]}))

    results = search.search_notes("p1", "NTILE", k=1)

    assert results[0]["source"] == "c.md"
    assert results[0]["score"] == pytest.approx(0.0, abs=1e-6)


def test_search_sees_a_note_changed_after_it_was_cached(monkeypatch, fake_openai_factory):
    _build_fake_index("p1", [[1.0, 0.0]], [{"source": "a.md", "chunk_index": 0, "text": "a"}])
    monkeypatch.setattr(search, "get_client", lambda: fake_openai_factory(vectors_by_text={"q": [1.0, 0.0]}))
    assert [r["source"] for r in search.search_notes("p1", "q")] == ["a.md"]

    _build_fake_index("p1", [[0.9, 0.1]], [{"source": "b.md", "chunk_index": 0, "text": "b"}])
    assert [r["source"] for r in search.search_notes("p1", "q")] == ["a.md", "b.md"]

    notes.delete("p1", "a.md")
    assert [r["source"] for r in search.search_notes("p1", "q")] == ["b.md"]
