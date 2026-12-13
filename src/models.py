"""Request options that differ between model families.

gpt-4o / gpt-4o-mini take temperature=0. Reasoning models such as gpt-6-luna reject any
temperature but the default, and in Chat Completions they only accept function tools with
reasoning_effort="none". Sending the wrong option is a 400, and the gate fails open on
errors, so a wrong option would let every question through instead of failing loudly.
"""

from src.config import settings

REASONING_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")


def is_reasoning(model: str) -> bool:
    return model.startswith(REASONING_PREFIXES)


def deterministic(model: str) -> dict:
    """Options for a call that should give the same answer every time (gate, expansion, eval judge)."""
    if is_reasoning(model):
        return {"reasoning_effort": settings.reasoning_effort}
    return {"temperature": 0}


def chat_options(model: str) -> dict:
    """Options for the chat loop and quiz writing, which keep the model's default temperature.
    Reasoning models need reasoning_effort="none" there because the chat loop offers tools."""
    if is_reasoning(model):
        return {"reasoning_effort": "none"}
    return {}
