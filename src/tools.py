"""Tool definitions (OpenAI function-calling schemas + implementations) for the study agent."""

import functools
import json
import uuid

from src.config import settings
from src.expand import expand_query
from src.gate import can_answer
from src.ingest import get_client
from src.models import chat_options
from src.search import search_notes as _search_notes
from src.tracker import get_weak_topics as _get_weak_topics
from src.tracker import record_answer as _record_answer

QUIZ_MODEL = settings.quiz_model


def search_notes(
    project_id: str,
    query: str,
    k: int = 5,
    _question: str | None = None,
    _trace=None,
    _memo: dict | None = None,
) -> list[dict]:
    """Search, check the results can answer, and retry with other wording if they cannot.

    _memo holds what this turn already worked out. The prompt asks the model to search a second
    time when the first misses, and that second call used to repeat the same checks from the top
    (same question, same chunks, same verdicts): about six model calls for nothing.
    """
    memo = _memo if _memo is not None else {}

    def search(text: str) -> list[dict]:
        key = ("search", text, k)
        if key not in memo:
            memo[key] = _search_notes(project_id, text, k=k, trace=_trace)
        return [dict(chunk) for chunk in memo[key]]

    def answerable(text: str, chunks: list[dict], question: str | None, stage: str) -> bool:
        key = ("gate", text, question, tuple(c["text"] for c in chunks))
        if key not in memo:
            verdict = can_answer(text, chunks, question, trace=_trace, stage=stage)
            # A verdict the gate gave only because it failed open is not worth keeping.
            if _trace is not None and _trace.gate and _trace.gate[-1].get("error"):
                return verdict
            memo[key] = verdict
        return memo[key]

    def expansion(text: str) -> list[str]:
        key = ("expand", text)
        if key not in memo:
            memo[key] = expand_query(text, trace=_trace)
        return memo[key]

    results = search(query)
    if not settings.answer_gate or answerable(query, results, _question, "first"):
        return results
    # The model's query is often just keywords and can miss what the user's own wording finds.
    if _question and _question != query:
        retry = search(_question)
        if answerable(_question, retry, None, "user_wording"):
            return retry
    # Still nothing: the question may describe a concept instead of naming it.
    if settings.query_expansion:
        terms = expansion(_question or query)
        if terms:
            expanded = f"{_question or query} {' '.join(terms)}"
            extra = search(expanded)
            if answerable(_question or query, extra, None, "expanded"):
                return extra
    return []


def generate_quiz(project_id: str, topic: str, difficulty: str = "medium", _trace=None) -> dict:
    chunks = _search_notes(project_id, topic, k=3, trace=_trace)
    if not chunks:
        return {"error": f"'{topic}'에 대한 노트를 찾지 못했습니다. 먼저 관련 노트를 색인했는지 확인하세요."}

    context = "\n\n".join(chunk["text"] for chunk in chunks)
    prompt = (
        f"다음 노트 내용을 바탕으로 '{topic}'에 대한 {difficulty} 난이도의 "
        "객관식 문제를 하나 만들어주세요.\n\n"
        f"노트 내용:\n{context}\n\n"
        '아래 JSON 형식으로만 답하세요: '
        '{"question": "...", "choices": ["...", "...", "...", "..."], '
        '"answer_index": 0, "explanation": "..."}'
    )

    response = get_client().chat.completions.create(
        model=QUIZ_MODEL,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
        **chat_options(QUIZ_MODEL),
    )
    if _trace is not None:
        _trace.add_usage("quiz", QUIZ_MODEL, getattr(response, "usage", None))
    quiz = json.loads(response.choices[0].message.content)
    choices = quiz.get("choices")
    answer_index = quiz.get("answer_index")
    if (
        not quiz.get("question")
        or not isinstance(choices, list)
        or len(choices) < 2
        or not isinstance(answer_index, int)
        or not 0 <= answer_index < len(choices)
    ):
        return {"error": "퀴즈를 만들지 못했어요. 다시 시도해주세요."}
    # The id lets the quiz card on screen be graded by the server later, and the
    # topic is what the weak-topic tracker files the result under.
    return {**quiz, "quiz_id": uuid.uuid4().hex, "topic": topic}


def record_answer(project_id: str, topic: str, correct: bool) -> dict:
    _record_answer(project_id, topic, correct)
    return {"recorded": True, "topic": topic, "correct": correct}


def get_weak_topics(project_id: str) -> list[dict]:
    return _get_weak_topics(project_id)


TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "search_notes",
            "description": "사용자의 공부 노트에서 관련 내용을 검색한다. 질문에 답하기 전에 항상 먼저 호출한다.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "검색할 질문/키워드"},
                    "k": {"type": "integer", "description": "가져올 결과 개수", "default": 5},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_quiz",
            "description": "특정 주제에 대해 노트 내용을 바탕으로 객관식 퀴즈를 하나 생성한다.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": (
                            "퀴즈를 낼 구체적인 개념 이름 (예: '제2정규형', 'Hash Join'). "
                            "'general'처럼 넓은 말은 쓰지 않는다."
                        ),
                    },
                    "difficulty": {
                        "type": "string",
                        "enum": ["easy", "medium", "hard"],
                        "default": "medium",
                    },
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "record_answer",
            "description": (
                "사용자가 채팅 글로 퀴즈에 답했을 때만 결과(정답/오답)를 주제별로 기록한다. "
                "퀴즈 카드에서 고른 답은 이미 기록되어 있다."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "correct": {"type": "boolean"},
                },
                "required": ["topic", "correct"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weak_topics",
            "description": "오답률이 높은 약점 주제 목록을 조회한다. 다음 퀴즈 주제를 정할 때 사용한다.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


def build_tool_functions(project_id: str, question: str | None = None, trace=None) -> dict:
    """Bind each tool to a specific project so the model never has to name one itself.
    trace (src/reqlog.Trace), when given, collects searches, gate decisions and token use."""
    memo: dict = {}  # shared by every search of this turn
    return {
        "search_notes": functools.partial(
            search_notes, project_id, _question=question, _trace=trace, _memo=memo
        ),
        "generate_quiz": functools.partial(generate_quiz, project_id, _trace=trace),
        "record_answer": functools.partial(record_answer, project_id),
        "get_weak_topics": functools.partial(get_weak_topics, project_id),
    }
