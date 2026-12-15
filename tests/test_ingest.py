import zipfile

import pytest

from src import db, ingest, notes, projects
from tests.conftest import pad


def test_chunk_text_splits_with_overlap():
    text = "a" * 10
    chunks = ingest.chunk_text(text, chunk_size=4, overlap=1)
    assert chunks == ["aaaa", "aaaa", "aaaa", "a"]


def test_chunk_text_shorter_than_chunk_size_returns_single_chunk():
    assert ingest.chunk_text("hello", chunk_size=800, overlap=100) == ["hello"]


def test_chunk_text_empty_string_returns_no_chunks():
    assert ingest.chunk_text("") == []


def test_chunk_text_strips_whitespace_only_chunks():
    text = "hello\n\n\n\nworld"
    chunks = ingest.chunk_text(text, chunk_size=5, overlap=0)
    assert all(c == c.strip() and c for c in chunks)


def test_read_note_reads_utf8_text_file(tmp_path):
    path = tmp_path / "note.md"
    path.write_text("한글 노트 내용", encoding="utf-8")
    assert ingest.read_note(path.name, path.read_bytes()) == "한글 노트 내용"


def test_embed_chunks_calls_client_and_returns_float32_array(monkeypatch, fake_openai_factory):
    fake_client = fake_openai_factory(vectors_by_text={"hello": [1.0, 2.0]})
    monkeypatch.setattr(ingest, "_client", None)
    monkeypatch.setattr(ingest, "get_client", lambda: fake_client)

    vectors = ingest.embed_chunks(["hello"])

    assert vectors.dtype.name == "float32"
    assert vectors.tolist() == [pad([1.0, 2.0])]
    assert fake_client.embeddings.calls == [["hello"]]


def _project():
    return projects.create_project("SQLD", "u1")["id"]


def _chunks(project_id):
    with db.connect() as conn:
        return conn.execute(
            "SELECT notes.name, chunks.chunk_index, chunks.section, chunks.text FROM chunks"
            " JOIN notes ON notes.id = chunks.note_id WHERE chunks.project_id = %s ORDER BY notes.name, chunk_index",
            (project_id,),
        ).fetchall()


def test_add_notes_stores_the_file_and_its_chunks(monkeypatch, fake_openai_factory):
    client = fake_openai_factory(vectors_by_text={"first note content": [3.0, 4.0]})
    monkeypatch.setattr(ingest, "get_client", lambda: client)
    project_id = _project()

    assert ingest.add_notes(project_id, [("a.md", b"first note content")]) == 1

    assert _chunks(project_id) == [("a.md", 0, "", "first note content")]
    with db.connect() as conn:
        vector = conn.execute("SELECT embedding FROM chunks").fetchone()[0]
    # Stored normalized, so an inner product is a cosine similarity.
    assert vector.to_list()[:2] == pytest.approx([0.6, 0.8])


def test_add_notes_raises_when_notes_have_no_readable_text():
    project_id = _project()

    with pytest.raises(ingest.NoTextError, match="읽을 수 있는 글자"):
        ingest.add_notes(project_id, [("blank.md", b"   \n\n")])

    assert notes.names(project_id) == set()


def test_add_notes_reads_docx(tmp_path, monkeypatch, fake_openai_factory):
    _write_docx(tmp_path / "lecture.docx", [("Heading1", "정규화"), (None, "이상 현상을 줄이는 과정")])
    monkeypatch.setattr(ingest, "get_client", lambda: fake_openai_factory())
    project_id = _project()

    ingest.add_notes(project_id, [("lecture.docx", (tmp_path / "lecture.docx").read_bytes())])

    assert _chunks(project_id) == [("lecture.docx", 0, "정규화", "이상 현상을 줄이는 과정")]


def test_add_notes_strips_nul_characters(monkeypatch, fake_openai_factory):
    monkeypatch.setattr(ingest, "get_client", lambda: fake_openai_factory())
    project_id = _project()

    ingest.add_notes(project_id, [("a.txt", b"be\x00fore")])

    assert _chunks(project_id)[0][3] == "before"


def test_add_notes_reuses_embeddings_for_unchanged_chunks(monkeypatch, fake_openai_factory):
    client = fake_openai_factory()
    monkeypatch.setattr(ingest, "get_client", lambda: client)
    project_id = _project()

    ingest.add_notes(project_id, [("a.md", b"## A\nfirst")])
    ingest.add_notes(project_id, [("b.md", b"## B\nsecond")])
    ingest.add_notes(project_id, [("a.md", b"## A\nfirst")])

    # Each text was paid for once, and re-uploading a note did not duplicate its chunks.
    assert client.embeddings.calls == [["A\nfirst"], ["B\nsecond"]]
    assert [row[0] for row in _chunks(project_id)] == ["a.md", "b.md"]


def test_a_failed_upload_leaves_the_subject_as_it_was(monkeypatch, fake_openai_factory):
    monkeypatch.setattr(ingest, "get_client", lambda: fake_openai_factory())
    project_id = _project()
    ingest.add_notes(project_id, [("a.md", b"first")])

    def down():
        raise RuntimeError("embeddings down")

    monkeypatch.setattr(ingest, "get_client", down)
    with pytest.raises(RuntimeError):
        ingest.add_notes(project_id, [("a.md", b"changed"), ("b.md", b"second")])

    assert _chunks(project_id) == [("a.md", 0, "", "first")]
    assert notes.names(project_id) == {"a.md"}


def _counts():
    with db.connect() as conn:
        return tuple(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("notes", "chunks"))


def test_deleting_a_note_removes_its_chunks_and_vectors(monkeypatch, fake_openai_factory):
    monkeypatch.setattr(ingest, "get_client", lambda: fake_openai_factory())
    project_id = _project()
    ingest.add_notes(project_id, [("a.md", b"first"), ("b.md", b"second")])

    assert notes.delete(project_id, "b.md") is True

    assert _counts() == (1, 1)
    assert [row[0] for row in _chunks(project_id)] == ["a.md"]
    assert notes.delete(project_id, "b.md") is False


def test_note_deletion_is_one_transaction(monkeypatch, fake_openai_factory):
    """A rollback brings back the note and its vectors together; a commit removes both together."""
    monkeypatch.setattr(ingest, "get_client", lambda: fake_openai_factory())
    project_id = _project()
    ingest.add_notes(project_id, [("a.md", b"first")])

    class Abort(Exception):
        pass

    with pytest.raises(Abort), db.transaction() as conn:
        conn.execute("DELETE FROM notes WHERE project_id = %s", (project_id,))
        # Inside the transaction the chunks are already gone...
        assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
        # ...while another connection still sees note and vector both.
        assert _counts() == (1, 1)
        raise Abort

    assert _counts() == (1, 1)


def test_deleting_a_subject_removes_its_notes_and_vectors(monkeypatch, fake_openai_factory):
    monkeypatch.setattr(ingest, "get_client", lambda: fake_openai_factory())
    project_id = _project()
    ingest.add_notes(project_id, [("a.md", b"first")])

    with db.connect() as conn:
        conn.execute("DELETE FROM projects WHERE id = %s", (project_id,))

    assert _counts() == (0, 0)


def test_embed_chunks_sends_large_inputs_in_batches(monkeypatch, fake_openai_factory):
    client = fake_openai_factory()
    monkeypatch.setattr(ingest, "get_client", lambda: client)
    monkeypatch.setattr(ingest, "EMBED_BATCH", 2)

    vectors = ingest.embed_chunks(["a", "b", "c", "d", "e"])

    assert [len(call) for call in client.embeddings.calls] == [2, 2, 1]
    assert len(vectors) == 5


def _write_docx(path, paragraphs):
    """A minimal .docx: (style, text) paragraphs in word/document.xml."""
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = ""
    for style, text in paragraphs:
        props = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        body += f"<w:p>{props}<w:r><w:t>{text}</w:t></w:r></w:p>"
    xml = f'<?xml version="1.0"?><w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", xml)


def test_read_note_reads_docx_headings_as_markdown(tmp_path):
    path = tmp_path / "n.docx"
    _write_docx(path, [("Heading1", "제목"), ("Heading2", "소제목"), (None, "본문"), (None, "")])

    assert ingest.read_note(path.name, path.read_bytes()) == "# 제목\n## 소제목\n본문"


def test_read_note_rejects_docx_that_expands_too_large(tmp_path, monkeypatch):
    path = tmp_path / "n.docx"
    _write_docx(path, [(None, "x" * 100)])
    monkeypatch.setattr(ingest, "MAX_DOCX_XML_BYTES", 10)

    with pytest.raises(ValueError):
        ingest.read_note(path.name, path.read_bytes())


def test_chunk_document_follows_headings_and_records_the_heading_path():
    text = "# 책\n## 1장\n본문 하나\n### 1.1절\n본문 둘\n## 2장\n본문 셋"

    assert ingest.chunk_document(text) == [
        {"section": "책 > 1장", "text": "본문 하나"},
        {"section": "책 > 1장 > 1.1절", "text": "본문 둘"},
        {"section": "책 > 2장", "text": "본문 셋"},
    ]


def test_chunk_document_ignores_hash_lines_inside_code_fences():
    text = "## 스크립트\n```bash\n# 이건 주석\nls\n```"

    chunks = ingest.chunk_document(text)

    assert [c["section"] for c in chunks] == ["스크립트"]
    assert "# 이건 주석" in chunks[0]["text"]


def test_chunk_document_keeps_a_trailing_hash_in_a_heading_title():
    assert ingest.chunk_document("## C#\n문법")[0]["section"] == "C#"


def test_chunk_document_text_without_headings_has_empty_section():
    assert ingest.chunk_document("그냥 메모") == [{"section": "", "text": "그냥 메모"}]


def test_chunk_document_splits_long_sections_on_line_boundaries():
    text = "## 긴 절\n" + "\n".join(f"문장 {i}번입니다." for i in range(10))

    chunks = ingest.chunk_document(text, chunk_size=40, overlap=0)

    assert len(chunks) > 1
    assert all(c["section"] == "긴 절" and len(c["text"]) <= 40 for c in chunks)
    # no sentence is cut in half
    assert "\n".join(c["text"] for c in chunks) == "\n".join(f"문장 {i}번입니다." for i in range(10))


def test_chunk_document_windows_a_single_line_longer_than_chunk_size():
    chunks = ingest.chunk_document("a" * 25, chunk_size=10, overlap=0)

    assert [len(c["text"]) for c in chunks] == [10, 10, 5]


def test_embedding_text_prefixes_the_heading_path():
    assert ingest.embedding_text({"section": "책 > 1장", "text": "본문"}) == "책 > 1장\n본문"
    assert ingest.embedding_text({"section": "", "text": "본문"}) == "본문"
