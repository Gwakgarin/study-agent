"""Does the answer gate pass whole-note requests ("summarize this note") and still block off-note topics?

Each question in eval/gate_requests.jsonl is searched in the SQLD evaluation notes and the chunks go
to the gate, as src/tools.py does. expect=true: the gate should pass. expect=false: it should block.
Needs OPENAI_API_KEY; costs a few cents.

    python -m scripts.check_gate_requests
"""

import json
from pathlib import Path

from eval.run_eval import CACHE_PATH, CORPUS_DIR, EmbeddingCache, build_index, load_chunks
from src import search
from src.config import settings
from src.gate import can_answer

PROJECT = "__gate_requests__"
SET_PATH = Path(__file__).resolve().parent.parent / "eval" / "gate_requests.jsonl"


def main() -> None:
    chunks = load_chunks(settings.chunk_size, settings.chunk_overlap, CORPUS_DIR)
    search.use_memory_index(PROJECT, build_index(chunks, EmbeddingCache(CACHE_PATH)), chunks)
    rows = [json.loads(line) for line in SET_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    passed = {True: [], False: []}
    for row in rows:
        results = search.search_notes(PROJECT, row["question"], k=5)
        passed[row["expect"]].append((row["id"], can_answer(row["question"], results)))
    for expect, label in ((True, "whole-note requests passed"), (False, "off-note topics passed (want 0)")):
        got = [i for i, ok in passed[expect] if ok]
        print(f"{label}: {len(got)}/{len(passed[expect])}  {sorted(got)}")


if __name__ == "__main__":
    main()
