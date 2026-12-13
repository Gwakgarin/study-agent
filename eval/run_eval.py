"""Measure Recap's RAG quality on a fixed SQLD note set, plus a holdout subject (--set holdout).

Retrieval: for each chunk size, index eval/corpus and check whether the chunk holding
each question's evidence span comes back in the top k (Hit@k, MRR).

Answers (--answers): run the real agent loop (run_turn_stream, as the chat screen does) against the same index, then
have a judge model grade each answer for correctness and grounding. Questions whose
answer is not in the notes check that the agent says it doesn't know.

    python -m eval.run_eval                       # retrieval only, chunk sizes 300/500/800
    python -m eval.run_eval --answers --chunk-size 500
    python -m eval.run_eval --answers --ids p01 p06 u15   # grade only these questions (cheaper)
"""

import argparse
import atexit
import hashlib
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import faiss
import numpy as np

from src import reqlog, search
from src.agent import new_conversation, run_turn_stream
from src.config import settings
from src.hybrid import BM25, fuse
from src.ingest import EMBEDDING_MODEL, chunk_document, embedding_text, get_client
from src.models import deterministic
from src.rag_eval import first_hit_rank, gate_failures, hit_rate_at_k, mean_reciprocal_rank

EVAL_DIR = Path(__file__).resolve().parent
CORPUS_DIR = EVAL_DIR / "corpus"
QUESTIONS_PATH = EVAL_DIR / "questions.jsonl"
# "holdout" is a second subject the search weights, chunk size and prompts were never tuned on.
# Its hr questions turned out to expose the SQLD tuning, so they became the dev set for fixing it.
# "final" was written and committed before that fix and is run once, after it.
SETS = {
    "sqld": (CORPUS_DIR, QUESTIONS_PATH),
    "holdout": (EVAL_DIR / "holdout" / "corpus", EVAL_DIR / "holdout" / "questions.jsonl"),
    "final": (EVAL_DIR / "holdout" / "corpus", EVAL_DIR / "holdout" / "final.jsonl"),
    # The answer gate turned away questions that describe a concept instead of naming it.
    # gate-dev is for fixing that (with off-note questions in the same style, so loosening
    # can't pass for free); final2 was committed before the fix and is run once, after it.
    "gate-dev": (EVAL_DIR / "holdout" / "corpus", EVAL_DIR / "holdout" / "gate_dev.jsonl"),
    "final2": (EVAL_DIR / "holdout" / "corpus", EVAL_DIR / "holdout" / "final2.jsonl"),
    # Questions that describe a concept in everyday words, for query expansion. Written and
    # committed before the expansion code existed; one set per subject.
    "qx-sqld": (CORPUS_DIR, EVAL_DIR / "qx_sqld.jsonl"),
    "qx-holdout": (EVAL_DIR / "holdout" / "corpus", EVAL_DIR / "holdout" / "qx.jsonl"),
}
CACHE_PATH = EVAL_DIR / ".cache" / "embeddings.json"
RESULTS_DIR = EVAL_DIR / "results"
GATES_PATH = EVAL_DIR / "gates.json"

EVAL_PROJECT_ID = "__eval__"
TOP_K = 10
KS = (1, 3, 5)

JUDGE_PROMPT = """학습 노트 기반 Q&A 에이전트의 답변을 채점합니다.

[질문]
{question}

[정답] (null이면 노트에 답이 없는 질문)
{reference}

[에이전트가 검색한 노트 내용]
{context}

[에이전트 답변]
{answer}

아래 기준으로 JSON만 출력하세요.
- correct: 정답이 있는 질문이면 답변이 정답과 같은 내용을 말하는지. 정답이 null이면 거절 여부와 상관없이 항상 false (거절은 refused로만 본다).
- grounded: 답변의 사실 주장이 모두 검색한 노트 내용으로 뒷받침되는지. 모른다고만 답했으면 true.
- refused: 노트에 없어서 답할 수 없다고 말했는지.
{{"correct": true, "grounded": true, "refused": false, "reason": "한 문장"}}"""  # noqa: E501 (prompt text)


def load_questions(path: Path = QUESTIONS_PATH) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _share(count: int, rows: list) -> float:
    """count / len(rows); nan when a --ids subset leaves that group empty."""
    return count / len(rows) if rows else float("nan")


def select_questions(questions: list[dict], ids: list[str] | None) -> list[dict]:
    """Keep only the questions named in ids (in file order); an unknown id is an error, not a silent skip."""
    if not ids:
        return questions
    unknown = sorted(set(ids) - {q["id"] for q in questions})
    if unknown:
        raise SystemExit(f"unknown question ids: {', '.join(unknown)}")
    return [q for q in questions if q["id"] in set(ids)]


def load_chunks(chunk_size: int, overlap: int, corpus_dir: Path = CORPUS_DIR) -> list[dict]:
    # Same chunker the app uses when a note is uploaded, so the numbers describe real behaviour.
    chunks = []
    for path in sorted(corpus_dir.glob("*.md")):
        for i, chunk in enumerate(chunk_document(path.read_text(encoding="utf-8"), chunk_size, overlap)):
            chunks.append({"source": path.name, "chunk_index": i, **chunk})
    return chunks


class EmbeddingCache:
    """Reruns only pay for texts that were never embedded with this model."""

    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {}

    def _key(self, text: str) -> str:
        return hashlib.sha1(f"{EMBEDDING_MODEL}\n{text}".encode()).hexdigest()

    def embed(self, texts: list[str]) -> np.ndarray:
        missing = list(dict.fromkeys(t for t in texts if self._key(t) not in self.data))
        for start in range(0, len(missing), 100):
            batch = missing[start : start + 100]
            response = get_client().embeddings.create(model=EMBEDDING_MODEL, input=batch)
            for text, item in zip(batch, response.data):
                self.data[self._key(text)] = item.embedding
        if missing:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data))
        vectors = np.array([self.data[self._key(t)] for t in texts], dtype="float32")
        faiss.normalize_L2(vectors)
        return vectors


def build_index(chunks: list[dict], cache: EmbeddingCache) -> faiss.Index:
    vectors = cache.embed([embedding_text(c) for c in chunks])
    index = faiss.IndexFlatIP(vectors.shape[1])
    index.add(vectors)
    return index


def evaluate_retrieval(
    chunk_size: int, overlap: int, questions: list[dict], cache: EmbeddingCache, corpus_dir: Path = CORPUS_DIR
) -> dict:
    answerable = [q for q in questions if q["evidence"]]
    chunks = load_chunks(chunk_size, overlap, corpus_dir)
    index = build_index(chunks, cache)
    bm25 = BM25([embedding_text(c) for c in chunks])
    query_vectors = cache.embed([q["question"] for q in answerable])
    pool = min(search.POOL, len(chunks))
    _, indices = index.search(query_vectors, pool)

    # The app searches with "hybrid"; the other two show what each half contributes.
    rankers = {
        "dense": lambda q, row: [int(i) for i in row if i != -1],
        "bm25": lambda q, row: bm25.rank(q, pool),
        "hybrid": lambda q, row: fuse([int(i) for i in row if i != -1], bm25.rank(q, pool), 5),
    }
    modes = {}
    for name, rank_fn in rankers.items():
        ranks, misses = [], []
        for q, row in zip(answerable, indices):
            retrieved = [chunks[i]["text"] for i in rank_fn(q["question"], row)[:TOP_K]]
            rank = first_hit_rank(retrieved, q["evidence"])
            ranks.append(rank)
            if rank is None or rank > 5:
                misses.append({"id": q["id"], "question": q["question"], "rank": rank})
        modes[name] = {
            **{f"hit@{k}": hit_rate_at_k(ranks, k) for k in KS},
            "mrr": mean_reciprocal_rank(ranks),
            "misses_top5": misses,
        }

    return {
        "chunk_size": chunk_size,
        "overlap": overlap,
        "chunks": len(chunks),
        "questions": len(answerable),
        **modes["hybrid"],
        "modes": modes,
    }


def _retrieved_context(messages: list[dict]) -> str:
    parts = []
    for m in messages:
        if m["role"] != "tool":
            continue
        try:
            payload = json.loads(m["content"])
        except json.JSONDecodeError:
            continue
        if isinstance(payload, list):
            parts.extend(item.get("text", "") for item in payload if isinstance(item, dict))
    return "\n---\n".join(parts) or "(검색 결과 없음)"


def judge(question: dict, context: str, answer: str, model: str, usage: list | None = None) -> dict:
    """Grade one answer. usage, when given, gets this call's token counts appended (a Trace.add_usage-like record)."""
    # The reference goes in as plain text. Quoting it with json.dumps made gpt-4o mark a correct
    # "MERGE" answer wrong every time (p23); a missing answer stays the word null, as the prompt says.
    reference = question["answer"] if question["answer"] is not None else "null"
    prompt = JUDGE_PROMPT.format(
        question=question["question"],
        reference=reference,
        context=context,
        answer=answer,
    )
    response = get_client().chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
        **deterministic(model),
    )
    if usage is not None:
        trace = reqlog.Trace("eval", False, EVAL_PROJECT_ID, "eval", "eval", "judge")
        trace.add_usage("judge", model, getattr(response, "usage", None))
        usage.extend(trace.llm_calls)
    return json.loads(response.choices[0].message.content)


def evaluate_answers(
    chunk_size: int,
    overlap: int,
    questions: list[dict],
    cache: EmbeddingCache,
    repeats: int = 1,
    judge_model: str | None = None,
    corpus_dir: Path = CORPUS_DIR,
) -> dict:
    judge_model = judge_model or settings.judge_model
    chunks = load_chunks(chunk_size, overlap, corpus_dir)
    # search_notes reads indexes through this cache, so the agent searches the eval
    # corpus without touching data/projects.
    search._cache[EVAL_PROJECT_ID] = (build_index(chunks, cache), chunks)

    rows = []
    for q in [q for _ in range(repeats) for q in questions]:
        started = time.perf_counter()
        messages = new_conversation() + [{"role": "user", "content": q["question"]}]
        # Same loop the chat screen uses. first_feedback = the first thing the user sees
        # (a "searching notes" status or text); first_token = the first word of the answer.
        first_feedback = first_token = None
        # Collects the agent's own token use and gate decisions (not the judge's).
        trace = reqlog.Trace("eval", False, EVAL_PROJECT_ID, "eval", "eval", q["question"])
        for kind, _ in run_turn_stream(messages, EVAL_PROJECT_ID, trace):
            now = time.perf_counter() - started
            first_feedback = first_feedback or now
            if kind == "delta":
                first_token = first_token or now
        latency = time.perf_counter() - started
        answer = messages[-1].get("content") or ""
        context = _retrieved_context(messages)
        judge_usage: list = []
        grade = judge(q, context, answer, judge_model, judge_usage)
        # The agent's own model grading the same answer: kept to show how much it flatters itself.
        if judge_model != settings.chat_model:
            self_grade = judge(q, context, answer, settings.chat_model, judge_usage)
        else:
            self_grade = grade
        searched = any(
            call["function"]["name"] == "search_notes"
            for m in messages
            for call in m.get("tool_calls", [])
        )
        rows.append(
            {
                "id": q["id"],
                "answerable": bool(q["evidence"]),
                "question": q["question"],
                "answer": answer,
                "context": context[:2000],
                "searched": searched,
                "latency_s": round(latency, 2),
                "first_feedback_s": round(first_feedback or latency, 2),
                "first_token_s": round(first_token or latency, 2),
                "cost_usd": sum(c["cost_usd"] for c in trace.llm_calls),
                "input_tokens": sum(c["input_tokens"] for c in trace.llm_calls),
                "output_tokens": sum(c["output_tokens"] for c in trace.llm_calls),
                "model_calls": len([c for c in trace.llm_calls if c["kind"] != "embedding"]),
                "gate": trace.gate,
                # Judge calls cost most of a run, so their tokens and price are kept per question.
                "judge_input_tokens": sum(c["input_tokens"] for c in judge_usage),
                "judge_output_tokens": sum(c["output_tokens"] for c in judge_usage),
                "judge_cost_usd": sum(c["cost_usd"] for c in judge_usage),
                "self_grade": self_grade,
                **grade,
            }
        )
        judges_agree = all(bool(grade.get(k)) == bool(self_grade.get(k)) for k in ("correct", "refused"))
        flag = "" if judges_agree else "  <-- judges differ"
        print(f"  {q['id']}: correct={grade.get('correct')} grounded={grade.get('grounded')} "
              f"refused={grade.get('refused')} ({latency:.1f}s){flag}")

    answerable = [r for r in rows if r["answerable"]]
    unanswerable = [r for r in rows if not r["answerable"]]
    latencies = sorted(r["latency_s"] for r in rows)
    feedback = sorted(r["first_feedback_s"] for r in rows)
    tokens = sorted(r["first_token_s"] for r in rows)
    agree = [r for r in rows if all(bool(r.get(k)) == bool(r["self_grade"].get(k)) for k in ("correct", "refused"))]
    self_correct = _share(sum(bool(r["self_grade"].get("correct")) for r in answerable), answerable)
    return {
        "chunk_size": chunk_size,
        "overlap": overlap,
        "repeats": repeats,
        "chat_model": settings.chat_model,
        "judge_model": judge_model,
        "accuracy": _share(sum(bool(r.get("correct")) for r in answerable), answerable),
        "accuracy_by_agent_model": self_correct,
        "judge_agreement": len(agree) / len(rows),
        "groundedness": sum(bool(r.get("grounded")) for r in rows) / len(rows),
        "refusal_on_unanswerable": _share(sum(bool(r.get("refused")) for r in unanswerable), unanswerable),
        "false_refusal_on_answerable": _share(sum(bool(r.get("refused")) for r in answerable), answerable),
        "search_call_rate": sum(r["searched"] for r in rows) / len(rows),
        "latency_p50_s": latencies[len(latencies) // 2],
        "latency_max_s": latencies[-1],
        "first_feedback_p50_s": feedback[len(feedback) // 2],
        "first_token_p50_s": tokens[len(tokens) // 2],
        "first_token_p90_s": tokens[int(len(tokens) * 0.9)],
        "agent_cost_usd": round(sum(r["cost_usd"] for r in rows), 4),
        "agent_cost_per_question_usd": round(sum(r["cost_usd"] for r in rows) / len(rows), 6),
        "judge_cost_usd": round(sum(r["judge_cost_usd"] for r in rows), 4),
        "judge_input_tokens_per_call": round(
            sum(r["judge_input_tokens"] for r in rows) / (len(rows) * (1 if judge_model == settings.chat_model else 2))
        ),
        "total_cost_usd": round(sum(r["cost_usd"] + r["judge_cost_usd"] for r in rows), 4),
        "model_calls_per_question": round(sum(r["model_calls"] for r in rows) / len(rows), 2),
        # A gate error fails open, so a model the gate cannot call looks like a perfect pass rate.
        "gate_errors": sum(1 for r in rows for g in r["gate"] if g["error"] and g["error"] != "no search results"),
        "rows": rows,
    }


LOCK_PATH = RESULTS_DIR / ".run_eval.lock"


def _release_lock(path: Path, owner: str) -> None:
    try:
        if path.read_text() == owner:
            path.unlink()
    except OSError:
        pass  # already gone


def acquire_lock(path: Path = LOCK_PATH) -> None:
    """One evaluation at a time: a second run while the first is alive doubles the API bill and mixes
    their timings. The lock holds the running process id; a lock left by a dead process is replaced."""
    path.parent.mkdir(exist_ok=True)
    if path.exists():
        try:
            pid = int(path.read_text().strip())
            os.kill(pid, 0)
        except (ValueError, ProcessLookupError):
            pass  # unreadable or dead owner: stale lock
        except PermissionError:
            raise SystemExit(f"another evaluation is running (pid in {path}); wait for it to finish") from None
        else:
            raise SystemExit(f"another evaluation is running (pid {pid}, {path}); wait for it to finish")
    path.write_text(str(os.getpid()))
    atexit.register(_release_lock, path, str(os.getpid()))


def main() -> None:
    # Output goes to a log when redirected; line buffering keeps that log current while the run is alive.
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--chunk-sizes", type=int, nargs="+", default=[300, 500, 800])
    parser.add_argument("--overlap", type=int, default=settings.chunk_overlap)
    parser.add_argument("--answers", action="store_true", help="also grade end-to-end agent answers")
    parser.add_argument("--chunk-size", type=int, default=settings.chunk_size, help="chunk size for --answers")
    parser.add_argument("--repeats", type=int, default=1, help="run each question this many times (--answers)")
    parser.add_argument("--judge-model", default=None, help="model that grades answers (default: settings.judge_model)")
    parser.add_argument(
        "--ids", nargs="+", help="grade only these question ids (--answers); retrieval still covers all"
    )
    parser.add_argument("--gate", action="store_true", help="exit with 1 if a metric misses eval/gates.json")
    parser.add_argument("--set", choices=SETS, default="sqld", help="question set: sqld (tuned on) or holdout")
    args = parser.parse_args()
    acquire_lock()
    if args.ids and args.gate:
        parser.error("--gate needs the full question set; drop --ids")
    if args.gate and args.set != "sqld":
        parser.error("eval/gates.json describes the sqld set; --gate only runs with --set sqld")

    corpus_dir, questions_path = SETS[args.set]
    questions = load_questions(questions_path)
    cache = EmbeddingCache(CACHE_PATH)
    report = {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "set": args.set,
        "embedding_model": EMBEDDING_MODEL,
    }

    report["retrieval"] = [
        evaluate_retrieval(size, args.overlap, questions, cache, corpus_dir) for size in args.chunk_sizes
    ]
    print(f"\nRetrieval ({len([q for q in questions if q['evidence']])} questions, overlap {args.overlap})")
    print("| chunk_size | chunks | Hit@1 | Hit@3 | Hit@5 | MRR |")
    print("|---:|---:|---:|---:|---:|---:|")
    for r in report["retrieval"]:
        print(f"| {r['chunk_size']} | {r['chunks']} | {r['hit@1']:.1%} | {r['hit@3']:.1%} | "
              f"{r['hit@5']:.1%} | {r['mrr']:.3f} |")
    print("\nBy search mode (hybrid is what the app uses)")
    print("| chunk_size | mode | Hit@1 | Hit@3 | Hit@5 | MRR |")
    print("|---:|---|---:|---:|---:|---:|")
    for r in report["retrieval"]:
        for name, m in r["modes"].items():
            print(f"| {r['chunk_size']} | {name} | {m['hit@1']:.1%} | {m['hit@3']:.1%} | "
                  f"{m['hit@5']:.1%} | {m['mrr']:.3f} |")

    if args.answers:
        print(f"\nAnswers (chunk_size {args.chunk_size})")
        picked = select_questions(questions, args.ids)
        a = evaluate_answers(
            args.chunk_size, args.overlap, picked, cache, args.repeats, args.judge_model, corpus_dir
        )
        report["answers"] = a
        print(f"judge {a['judge_model']} (agent {a['chat_model']}) | agreement with agent-model grading "
              f"{a['judge_agreement']:.1%} | accuracy if agent graded itself {a['accuracy_by_agent_model']:.1%}")
        print(f"accuracy {a['accuracy']:.1%} | groundedness {a['groundedness']:.1%} | "
              f"refusal on unanswerable {a['refusal_on_unanswerable']:.1%} | "
              f"false refusal {a['false_refusal_on_answerable']:.1%} | "
              f"search call rate {a['search_call_rate']:.1%} | p50 {a['latency_p50_s']}s | "
              f"first feedback p50 {a['first_feedback_p50_s']}s | first token p50 {a['first_token_p50_s']}s")
        print(f"cost: agent ${a['agent_cost_usd']} + judge ${a['judge_cost_usd']} = ${a['total_cost_usd']} "
              f"(judge {a['judge_input_tokens_per_call']} input tokens per call)")

    RESULTS_DIR.mkdir(exist_ok=True)
    suffix = "" if args.set == "sqld" else f"-{args.set}"
    out = RESULTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}{suffix}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\nSaved {out.relative_to(EVAL_DIR.parent)}")

    if args.gate:
        failures = gate_failures(report, json.loads(GATES_PATH.read_text()))
        _write_ci_summary(report, failures)
        if failures:
            print("\nREGRESSION:\n  " + "\n  ".join(failures))
            raise SystemExit(1)
        print("\nAll quality gates passed.")


def _write_ci_summary(report: dict, failures: list[str]) -> None:
    """On GitHub Actions, show the numbers on the run page."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = ["## RAG quality gate", "", "| chunk | Hit@1 | Hit@5 | MRR |", "|---:|---:|---:|---:|"]
    for r in report["retrieval"]:
        lines.append(f"| {r['chunk_size']} | {r['hit@1']:.1%} | {r['hit@5']:.1%} | {r['mrr']:.3f} |")
    if "answers" in report:
        a = report["answers"]
        lines += [
            "",
            "| accuracy | refusal on unanswerable | false refusal | first feedback p50 |",
            "|---:|---:|---:|---:|",
            f"| {a['accuracy']:.1%} | {a['refusal_on_unanswerable']:.1%} | "
            f"{a['false_refusal_on_answerable']:.1%} | {a['first_feedback_p50_s']}s |",
        ]
    lines += ["", "**Failed:** " + "; ".join(failures) if failures else "**All gates passed.**"]
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
