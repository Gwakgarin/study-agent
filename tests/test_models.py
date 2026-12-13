"""Request options per model family (src/models.py)."""

import pytest

from src import models
from src.config import settings


@pytest.mark.parametrize("name", ["gpt-6-luna", "gpt-5-mini", "o3-mini", "o4-mini"])
def test_reasoning_models_are_recognised(name):
    assert models.is_reasoning(name)


@pytest.mark.parametrize("name", ["gpt-4o", "gpt-4o-mini", "text-embedding-3-small"])
def test_other_models_are_not_reasoning(name):
    assert not models.is_reasoning(name)


def test_deterministic_uses_temperature_zero_for_gpt4o():
    assert models.deterministic("gpt-4o-mini") == {"temperature": 0}
    assert models.deterministic("gpt-4o") == {"temperature": 0}


def test_deterministic_sends_reasoning_effort_not_temperature_for_reasoning_models(monkeypatch):
    monkeypatch.setattr(settings, "reasoning_effort", "low")
    assert models.deterministic("gpt-6-luna") == {"reasoning_effort": "low"}
    assert "temperature" not in models.deterministic("gpt-6-luna")


def test_chat_options_are_empty_for_gpt4o():
    assert models.chat_options("gpt-4o-mini") == {}


def test_chat_options_pin_effort_none_for_reasoning_models_whatever_the_setting(monkeypatch):
    # The chat loop offers tools, which reasoning models only accept with effort "none".
    monkeypatch.setattr(settings, "reasoning_effort", "high")
    assert models.chat_options("gpt-6-luna") == {"reasoning_effort": "none"}
