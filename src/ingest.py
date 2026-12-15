"""Read uploaded notes, chunk them, embed with OpenAI, and store them for search."""

import hashlib
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import numpy as np
from openai import OpenAI
from pypdf import PdfReader

from src import db
from src.config import settings

EMBEDDING_MODEL = settings.embedding_model
CHUNK_SIZE = settings.chunk_size
CHUNK_OVERLAP = settings.chunk_overlap

SUPPORTED_SUFFIXES = (".pdf", ".md", ".txt", ".docx")

# OpenAI accepts up to 2048 inputs per embeddings call; stay well under it.
EMBED_BATCH = 100
# A .docx is a zip: refuse ones that would expand into something absurd.
MAX_DOCX_XML_BYTES = 20 * 1024 * 1024

_client: OpenAI | None = None


def get_client() -> OpenAI:
    global _client
    if _client is None:
        if not settings.openai_api_key:
            raise RuntimeError(
                "OPENAI_API_KEY is not set. Copy .env.example to .env and add your key."
            )
        _client = OpenAI(
            api_key=settings.openai_api_key,
            timeout=settings.openai_timeout_seconds,
            max_retries=settings.openai_max_retries,
        )
    return _client


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DOCX_HEADING = re.compile(r"^heading\s*(\d)$", re.IGNORECASE)


def _docx_to_markdown(data: bytes) -> str:
    """Paragraph text from word/document.xml, with Word headings turned into '#' lines."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        info = archive.getinfo("word/document.xml")
        if info.file_size > MAX_DOCX_XML_BYTES:
            raise ValueError("문서가 너무 커서 읽을 수 없어요.")
        root = ET.fromstring(archive.read(info))

    lines = []
    for paragraph in root.iter(f"{_W}p"):
        text = "".join(node.text or "" for node in paragraph.iter(f"{_W}t")).strip()
        if not text:
            continue
        style = paragraph.find(f"{_W}pPr/{_W}pStyle")
        match = _DOCX_HEADING.match(style.get(f"{_W}val", "")) if style is not None else None
        lines.append(f"{'#' * int(match.group(1))} {text}" if match else text)
    return "\n".join(lines)


def read_note(name: str, data: bytes) -> str:
    """The text of one note file; the name's suffix says how to read it."""
    suffix = Path(name).suffix.lower()
    if suffix == ".pdf":
        reader = PdfReader(io.BytesIO(data))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    if suffix == ".docx":
        return _docx_to_markdown(data)
    return data.decode("utf-8")


def load_text(path: Path) -> str:
    return read_note(path.name, path.read_bytes())


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    chunks = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        chunks.append(text[start:end])
        start += chunk_size - overlap
    return [c.strip() for c in chunks if c.strip()]


_HEADING = re.compile(r"^(#{1,6})\s+(.+?)(?:\s+#+)?\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


def _sections(text: str) -> list[tuple[str, str]]:
    """Split a note at its headings into (heading path, body) pairs.

    '#' lines inside code fences are code comments, not headings.
    """
    sections: list[tuple[str, str]] = []
    stack: list[tuple[int, str]] = []
    body: list[str] = []
    in_fence = False

    def flush():
        joined = "\n".join(body).strip()
        if joined:
            sections.append((" > ".join(title for _, title in stack), joined))
        body.clear()

    for line in text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        heading = None if in_fence else _HEADING.match(line)
        if heading:
            flush()
            level = len(heading.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading.group(2)))
        else:
            body.append(line)
    flush()
    return sections


def _pack_lines(body: str, chunk_size: int, overlap: int) -> list[str]:
    """Group whole lines up to chunk_size so long sections don't split mid-sentence."""
    pieces: list[str] = []
    current = ""
    for line in body.splitlines():
        if len(line) > chunk_size:
            if current:
                pieces.append(current)
                current = ""
            pieces.extend(chunk_text(line, chunk_size, overlap))
        elif current and len(current) + 1 + len(line) > chunk_size:
            pieces.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        pieces.append(current)
    return [p.strip() for p in pieces if p.strip()]


def chunk_document(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[dict]:
    """Chunks that follow the note's own structure: [{"section": "Ch1 > NULL", "text": ...}].

    A section that fits in chunk_size stays one chunk, so an answer and the heading that
    explains it are not cut apart. Text without headings still gets sentence-aligned chunks.
    """
    chunks = []
    for section, body in _sections(text):
        pieces = [body] if len(body) <= chunk_size else _pack_lines(body, chunk_size, overlap)
        chunks.extend({"section": section, "text": piece} for piece in pieces)
    return chunks


def embedding_text(entry: dict) -> str:
    """What gets embedded: the heading path gives a short chunk the context its body lacks."""
    section = entry.get("section")
    return f"{section}\n{entry['text']}" if section else entry["text"]


def embed_chunks(chunks: list[str]) -> np.ndarray:
    vectors = []
    for start in range(0, len(chunks), EMBED_BATCH):
        response = get_client().embeddings.create(model=EMBEDDING_MODEL, input=chunks[start : start + EMBED_BATCH])
        vectors.extend(item.embedding for item in response.data)
    return np.array(vectors, dtype="float32")


def normalize(vectors: np.ndarray) -> np.ndarray:
    """Scale each row to length 1, so an inner product is a cosine similarity."""
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return (vectors / np.where(norms == 0, 1, norms)).astype("float32")


def embedding_key(text: str) -> str:
    return hashlib.sha1(f"{EMBEDDING_MODEL}\n{text}".encode()).hexdigest()


class NoTextError(ValueError):
    """Nothing readable was found; the message is safe to show to the user."""


def _chunk_note(name: str, data: bytes) -> list[dict]:
    # Postgres text cannot hold NUL, which some PDFs produce.
    text = read_note(name, data).replace("\x00", "")
    return [{"chunk_index": i, **chunk} for i, chunk in enumerate(chunk_document(text))]


def _vectors_for(project_id: str, texts: list[str]) -> list[np.ndarray]:
    """Embed texts, paying only for ones this subject has not embedded before (same text + model)."""
    keys = [embedding_key(t) for t in texts]
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT embedding_key, embedding FROM chunks WHERE project_id = %s AND embedding_key = ANY(%s)",
            (project_id, keys),
        ).fetchall()
    known = dict(rows)
    missing = list(dict.fromkeys(k for k in keys if k not in known))
    if missing:
        by_key = dict(zip(keys, texts))
        known.update(zip(missing, normalize(embed_chunks([by_key[k] for k in missing]))))
    return [known[k] for k in keys]


def add_notes(project_id: str, files: list[tuple[str, bytes]]) -> int:
    """Store notes (replacing ones with the same name) with their chunks and vectors.

    Embedding happens first and everything is written in one transaction, so a failed
    upload leaves the subject as it was. Returns the number of chunks written.
    """
    files = list(dict(files).items())
    chunked = [(name, data, _chunk_note(name, data)) for name, data in files]
    entries = [c for _, _, chunks in chunked for c in chunks]
    if not entries:
        with db.connect() as conn:
            others = conn.execute(
                "SELECT COUNT(*) FROM chunks JOIN notes ON notes.id = chunks.note_id"
                " WHERE chunks.project_id = %s AND NOT notes.name = ANY(%s)",
                (project_id, [name for name, _ in files]),
            ).fetchone()[0]
        if not others:
            raise NoTextError("노트에서 읽을 수 있는 글자를 찾지 못했어요. 스캔한 이미지 PDF는 아직 지원하지 않아요.")

    texts = [embedding_text(c) for c in entries]
    vectors = iter(_vectors_for(project_id, texts) if texts else [])

    with db.transaction() as conn:
        for name, data, chunks in chunked:
            note_id = conn.execute(
                "INSERT INTO notes (project_id, name, content) VALUES (%s, %s, %s)"
                " ON CONFLICT (project_id, name) DO UPDATE SET content = excluded.content"
                " RETURNING id",
                (project_id, name, data),
            ).fetchone()[0]
            conn.execute("DELETE FROM chunks WHERE note_id = %s", (note_id,))
            rows = [
                (
                    note_id,
                    project_id,
                    chunk["chunk_index"],
                    chunk.get("section", ""),
                    chunk["text"],
                    embedding_key(embedding_text(chunk)),
                    next(vectors),
                )
                for chunk in chunks
            ]
            # Sent in one batch: a row at a time would be a network round trip per chunk.
            with conn.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO chunks (note_id, project_id, chunk_index, section, text, embedding_key, embedding)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    rows,
                )
    return len(entries)


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 3:
        raise SystemExit("Usage: python -m src.ingest <project_id> <note file> [<note file> ...]")
    count = add_notes(sys.argv[1], [(Path(p).name, Path(p).read_bytes()) for p in sys.argv[2:]])
    print(f"Indexed {count} chunks from {len(sys.argv) - 2} files.")
