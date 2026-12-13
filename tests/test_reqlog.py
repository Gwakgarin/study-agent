import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import server
from src import agent, auth, gate, projects, quizzes, reqlog, search, sessions, tracker, usage
from tests.conftest import FakeOpenAI, make_message_response, make_stream


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "study-agent.db"
    for module in (sessions, projects, auth, usage, quizzes, tracker, reqlog):
        monkeypatch.setattr(module, "DB_PATH", db_path)
    monkeypatch.setattr(projects, "PROJECTS_ROOT", tmp_path / "projects")
    c = TestClient(server.app)
    c.post("/api/auth/signup", json={"username": "alice", "password": "password1"})
    return c


def _body(client, message="정규화가 뭐야?"):
    project_id = client.post("/api/projects", json={"name": "A"}).json()["id"]
    session_id = client.post("/api/session", json={"project_id": project_id}).json()["session_id"]
    return {"session_id": session_id, "project_id": project_id, "message": message}


def _rows():
    conn = sqlite3.connect(reqlog.DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM request_log ORDER BY id")]
    conn.close()
    return rows


def _usage(prompt, completion):
    return SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)


def test_cost_uses_configured_prices():
    assert reqlog.cost_of("gpt-4o-mini", 1_000_000, 1_000_000) == pytest.approx(0.75)


def test_cached_input_is_billed_at_the_cached_price():
    # 600k fresh at $0.15 + 400k cached at $0.075 + 1M output at $0.60
    assert reqlog.cost_of("gpt-4o-mini", 1_000_000, 1_000_000, 400_000) == pytest.approx(0.09 + 0.03 + 0.60)
    assert reqlog.cost_of("gpt-6-luna", 1_000_000, 0, 1_000_000) == pytest.approx(0.01)
    # A cached count above the input count is clamped, never a negative fresh part.
    assert reqlog.cost_of("gpt-6-luna", 100, 0, 500) == pytest.approx(100 * 0.01 / 1_000_000)


def test_unknown_model_is_billed_at_the_highest_price_in_the_table():
    # gpt-4o is the most expensive row: $2.50 input, $1.25 cached, $10 output per million.
    assert reqlog.cost_of("gpt-6-lunna", 1_000_000, 1_000_000) == pytest.approx(12.50)
    assert reqlog.cost_of("gpt-6-lunna", 1_000_000, 0, 1_000_000) == pytest.approx(1.25)
    assert reqlog.cost_of("gpt-6-lunna", 1000, 1000) > 0


def test_unknown_model_is_marked_unpriced():
    trace = reqlog.Trace("u", False, "p", "s", "chat", "q")
    trace.add_usage("chat", "gpt-6-lunna", _usage(1000, 10))
    trace.add_usage("chat", "gpt-6-luna", _usage(1000, 10))
    assert [c["priced"] for c in trace.llm_calls] == [False, True]
    assert trace.llm_calls[0]["cost_usd"] > trace.llm_calls[1]["cost_usd"] > 0


def test_chat_request_is_logged_with_search_gate_tokens_and_cost(client, monkeypatch):
    def reply(messages, project_id, trace=None):
        trace.add_search("정규화", [{"id": "sqld.md#3", "score": 0.81}])
        trace.add_gate("first", "정규화", True, "정규화")
        trace.add_usage("chat", "gpt-4o-mini", _usage(1000, 200))
        messages.append({"role": "assistant", "content": "답"})
        return messages

    monkeypatch.setattr(server, "run_turn", reply)
    body = _body(client)

    assert client.post("/api/chat", json=body).status_code == 200

    [row] = _rows()
    assert row["question"] == "정규화가 뭐야?"
    assert row["status"] == "ok" and row["endpoint"] == "chat"
    assert row["input_tokens"] == 1000 and row["output_tokens"] == 200
    assert row["cost_usd"] == pytest.approx((1000 * 0.15 + 200 * 0.60) / 1_000_000)
    assert json.loads(row["searches"]) == [{"query": "정규화", "chunks": [{"id": "sqld.md#3", "score": 0.81}]}]
    assert json.loads(row["gate"])[0]["answerable"] is True
    # The account id itself is not stored.
    me = client.get("/api/auth/me").json()
    assert me["id"] not in json.dumps(row)


def test_failed_chat_is_still_logged_as_an_error(client, monkeypatch):
    def failing(messages, project_id, trace=None):
        trace.add_usage("chat", "gpt-4o-mini", _usage(500, 0))
        raise server.ToolLoopError("loop")

    monkeypatch.setattr(server, "run_turn", failing)

    assert client.post("/api/chat", json=_body(client)).status_code == 502

    [row] = _rows()
    assert row["status"] == "error" and "ToolLoopError" in row["error"]
    assert row["input_tokens"] == 500


def test_stream_logs_first_token_time_and_errors(client, monkeypatch):
    def failing(messages, project_id, trace=None):
        yield "delta", "반쯤"
        raise server.ToolLoopError("loop")

    monkeypatch.setattr(server, "run_turn_stream", failing)

    client.post("/api/chat/stream", json=_body(client))

    [row] = _rows()
    assert row["endpoint"] == "stream" and row["status"] == "error"
    assert row["first_token_ms"] is not None


def test_daily_request_limit_blocks_after_the_cap(client, monkeypatch):
    monkeypatch.setattr(server.settings, "chat_limit_per_day", 2)
    monkeypatch.setattr(server, "run_turn", lambda messages, project_id, trace=None: messages)
    body = _body(client)

    codes = [client.post("/api/chat", json=body).status_code for _ in range(3)]

    assert codes == [200, 200, 429]
    assert "오늘 질문 한도를 다 썼어요" in client.post("/api/chat", json=body).json()["detail"]


def test_guest_daily_limit_message_points_to_saving_the_account(client, monkeypatch):
    monkeypatch.setattr(server.settings, "guest_chat_limit_per_day", 1)
    monkeypatch.setattr(server, "run_turn", lambda messages, project_id, trace=None: messages)
    guest = TestClient(server.app)
    guest.post("/api/auth/guest")
    body = _body(guest)

    assert guest.post("/api/chat", json=body).status_code == 200
    blocked = guest.post("/api/chat", json=body)

    assert blocked.status_code == 429
    assert blocked.json()["detail"] == (
        "오늘 게스트 질문 한도를 다 썼어요. 기록을 저장하면 더 많이 쓸 수 있어요."
    )


def test_daily_cost_limit_stops_everyone(client, monkeypatch):
    monkeypatch.setattr(server.settings, "daily_cost_limit_usd", 0.001)

    def expensive(messages, project_id, trace=None):
        trace.add_usage("chat", "gpt-4o", _usage(1000, 0))  # $0.0025
        return messages

    monkeypatch.setattr(server, "run_turn", expensive)
    body = _body(client)

    assert client.post("/api/chat", json=body).status_code == 200
    blocked = client.post("/api/chat", json=body)
    assert blocked.status_code == 503
    # Another account is stopped too: the cap is shared.
    other = TestClient(server.app)
    other.post("/api/auth/signup", json={"username": "bob", "password": "password1"})
    assert other.post("/api/chat", json=_body(other)).status_code == 503


def test_a_failed_log_write_does_not_break_the_answer(client, monkeypatch):
    monkeypatch.setattr(server, "run_turn", lambda messages, project_id, trace=None: messages)
    body = _body(client)

    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(reqlog.Trace, "_write", locked)

    assert client.post("/api/chat", json=body).status_code == 200


def test_old_rows_are_removed_after_retention(client, monkeypatch):
    monkeypatch.setattr(server, "run_turn", lambda messages, project_id, trace=None: messages)
    body = _body(client)
    client.post("/api/chat", json=body)
    conn = sqlite3.connect(reqlog.DB_PATH)
    with conn:
        conn.execute("UPDATE request_log SET created_at = '2000-01-01T00:00:00+00:00'")
    conn.close()

    client.post("/api/chat", json=body)

    assert len(_rows()) == 1


def test_stream_records_usage_from_the_final_chunk(monkeypatch):
    stream = make_stream(["답"])
    stream.append(SimpleNamespace(choices=[], usage=_usage(300, 20)))
    fake = FakeOpenAI(chat_responses=[stream])
    monkeypatch.setattr(agent, "get_client", lambda: fake)
    monkeypatch.setattr(agent, "build_tool_functions", lambda project_id, question=None, trace=None: {})
    trace = reqlog.Trace("u", False, "p", "s", "stream", "q")

    list(agent.run_turn_stream(agent.new_conversation(), "p1", trace))

    assert fake.chat.completions.calls[0]["stream_options"] == {"include_usage": True}
    assert trace.llm_calls == [
        {
            "kind": "chat",
            "model": agent.CHAT_MODEL,
            "input_tokens": 300,
            "cached_input_tokens": 0,
            "output_tokens": 20,
            "cost_usd": reqlog.cost_of(agent.CHAT_MODEL, 300, 20),
            "priced": True,
            "usage_missing": False,
        }
    ]


def test_gate_logs_concept_and_marks_errors_as_skipped(monkeypatch):
    fake = FakeOpenAI(chat_responses=[make_message_response('{"concept": "정규화", "answerable": false}')])
    monkeypatch.setattr(gate, "get_client", lambda: fake)
    trace = reqlog.Trace("u", False, "p", "s", "chat", "q")

    assert gate.can_answer("q", [{"text": "x"}], trace=trace, stage="first") is False
    monkeypatch.setattr(gate, "get_client", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert gate.can_answer("q", [{"text": "x"}], trace=trace, stage="user_wording") is True

    assert trace.gate[0] == {"stage": "first", "query": "q", "answerable": False, "concept": "정규화", "error": None}
    assert trace.gate[1]["answerable"] is True and "down" in trace.gate[1]["error"]


def test_search_logs_chunk_ids_without_changing_what_the_model_sees(monkeypatch, tmp_path):
    import faiss
    import numpy as np

    vectors = np.eye(4, dtype="float32")
    index = faiss.IndexFlatIP(4)
    index.add(vectors)
    metadata = [{"source": "a.md", "section": "", "text": f"조각 {i}"} for i in range(4)]
    search._cache["p-log"] = (index, metadata)
    fake = FakeOpenAI(vectors_by_text={"조각 2": [0, 0, 1, 0]})
    monkeypatch.setattr(search, "get_client", lambda: fake)
    trace = reqlog.Trace("u", False, "p", "s", "chat", "q")
    try:
        results = search.search_notes("p-log", "조각 2", k=2, trace=trace)
    finally:
        search.invalidate("p-log")

    assert set(results[0]) == {"source", "section", "text", "score"}
    assert trace.searches[0]["chunks"][0] == {"id": reqlog.chunk_id("a.md", 2, "조각 2"), "score": 1.0}
    assert trace.searches[0]["chunks"][0]["id"].startswith("a.md#2:")
    assert trace.llm_calls[0]["kind"] == "embedding"


def test_cached_input_tokens_are_kept_apart(client, monkeypatch):
    def reply(messages, project_id, trace=None):
        usage = SimpleNamespace(
            prompt_tokens=2000, completion_tokens=10, prompt_tokens_details=SimpleNamespace(cached_tokens=1536)
        )
        trace.add_usage("chat", "gpt-4o-mini", usage)
        return messages

    monkeypatch.setattr(server, "run_turn", reply)

    client.post("/api/chat", json=_body(client))

    [row] = _rows()
    assert row["input_tokens"] == 2000 and row["cached_input_tokens"] == 1536
    assert row["cost_usd"] == pytest.approx((464 * 0.15 + 1536 * 0.075 + 10 * 0.60) / 1_000_000)


def test_server_start_removes_expired_rows(client, monkeypatch):
    monkeypatch.setattr(server, "run_turn", lambda messages, project_id, trace=None: messages)
    client.post("/api/chat", json=_body(client))
    conn = sqlite3.connect(reqlog.DB_PATH)
    with conn:
        conn.execute("UPDATE request_log SET created_at = '2000-01-01T00:00:00+00:00'")
    conn.close()

    with TestClient(server.app):  # runs the startup hook
        pass

    assert _rows() == []


def test_delete_user_removes_only_that_account(client, monkeypatch):
    monkeypatch.setattr(server, "run_turn", lambda messages, project_id, trace=None: messages)
    client.post("/api/chat", json=_body(client))
    other = TestClient(server.app)
    other.post("/api/auth/signup", json={"username": "bob", "password": "password1"})
    other.post("/api/chat", json=_body(other))
    alice = client.get("/api/auth/me").json()["id"]

    assert reqlog.delete_user(alice) == 1

    [row] = _rows()
    assert row["user_hash"] == reqlog.hash_user(other.get("/api/auth/me").json()["id"])
