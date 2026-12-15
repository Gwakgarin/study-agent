"""Shared fixtures: fake OpenAI client so tests never hit the network or need an API key."""

import os
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql
from pydantic import SecretStr

from src import db, search
from src.config import settings

# Never DATABASE_URL: the tests empty every table, so they only run against a local throwaway server.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://recap:recap@localhost:5544/recap_test")
settings.database_url = SecretStr(TEST_DATABASE_URL)


@pytest.fixture(scope="session", autouse=True)
def test_database():
    """Refuse anything but a local server, and create the test database on first use."""
    url = urlsplit(TEST_DATABASE_URL)
    if url.hostname not in ("localhost", "127.0.0.1"):
        pytest.exit(f"TEST_DATABASE_URL must be local, not {url.hostname}")
    name = url.path.lstrip("/")
    with psycopg.connect(urlunsplit(url._replace(path="/postgres")), autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


@pytest.fixture(autouse=True)
def clean_database(test_database, monkeypatch):
    monkeypatch.setattr(settings, "database_url", SecretStr(TEST_DATABASE_URL))
    with db.connect() as conn:
        tables = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
        conn.execute("TRUNCATE " + ", ".join(t[0] for t in tables) + " RESTART IDENTITY CASCADE")
    search._cache.clear()
    search._memory.clear()


def pad(vector):
    """Fake embeddings only fill the first few of the column's dimensions."""
    return list(vector) + [0.0] * (db.EMBEDDING_DIM - len(vector))


class FakeEmbeddings:
    def __init__(self, vectors_by_text=None, default_dim=8):
        self.vectors_by_text = vectors_by_text or {}
        self.default_dim = default_dim
        self.calls = []

    def create(self, model, input):
        self.calls.append(input)
        data = [
            SimpleNamespace(embedding=pad(self.vectors_by_text.get(text, [0.0] * self.default_dim)))
            for text in input
        ]
        return SimpleNamespace(data=data)


class FakeChatCompletions:
    def __init__(self, responses):
        # responses: list of SimpleNamespace(choices=[...]) returned in order, one per call
        self._responses = list(responses)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


class FakeOpenAI:
    def __init__(self, vectors_by_text=None, chat_responses=None):
        self.embeddings = FakeEmbeddings(vectors_by_text)
        self.chat = SimpleNamespace(completions=FakeChatCompletions(chat_responses or []))


def make_message_response(content):
    """Build a fake chat.completions.create response with no tool calls."""
    message = SimpleNamespace(
        role="assistant",
        content=content,
        tool_calls=None,
        model_dump=lambda exclude_none=True: {"role": "assistant", "content": content},
    )
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def make_tool_call_response(tool_calls):
    """tool_calls: list of (id, name, arguments_json_str)."""
    calls = [
        SimpleNamespace(id=tc_id, function=SimpleNamespace(name=name, arguments=args))
        for tc_id, name, args in tool_calls
    ]
    message = SimpleNamespace(
        role="assistant",
        content=None,
        tool_calls=calls,
        model_dump=lambda exclude_none=True: {
            "role": "assistant",
            "tool_calls": [
                {"id": c.id, "function": {"name": c.function.name, "arguments": c.function.arguments}}
                for c in calls
            ],
        },
    )
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


@pytest.fixture
def fake_openai_factory():
    return FakeOpenAI


def make_stream(text_pieces=(), tool_calls=()):
    """Fake stream=True response: text deltas, then tool calls split into pieces.

    tool_calls: list of (index, id, name, [argument pieces]).
    """
    chunks = [SimpleNamespace(choices=[])]  # usage-only chunks have no choices

    def chunk(content=None, calls=None):
        delta = SimpleNamespace(content=content, tool_calls=calls)
        return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])

    for piece in text_pieces:
        chunks.append(chunk(content=piece))
    for index, call_id, name, arg_pieces in tool_calls:
        head = SimpleNamespace(index=index, id=call_id, function=SimpleNamespace(name=name, arguments=""))
        chunks.append(chunk(calls=[head]))
        for arg in arg_pieces:
            rest = SimpleNamespace(index=index, id=None, function=SimpleNamespace(name=None, arguments=arg))
            chunks.append(chunk(calls=[rest]))
    return chunks
