"""Unit tests for the agent operating principles (the Markdown rules every channel follows)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.agent import instructions
from app.agent.access import AgentActor
from app.agent.runtime import _system_prompt
from app.models.agent import AgentTier
from app.models.settings import AgentSettings

DEFAULT_MARKER = "اصول کار دستیار پنل"


def test_default_principles_file_is_shipped() -> None:
    text = instructions.default_instructions()

    assert text
    assert DEFAULT_MARKER in text
    # The rules must cover the topics operators rely on.
    for topic in ("امنیت", "کار با ابزارها", "الگوی پاسخ", "مرزها"):
        assert topic in text
    assert len(text) <= instructions.MAX_INSTRUCTIONS_CHARS


def test_sanitize_normalises_newlines_and_drops_control_characters() -> None:
    messy = "خط اول\r\nخط دوم\rخط سوم\x00\x07   \n\n"

    cleaned = instructions.sanitize(messy)

    assert cleaned == "خط اول\nخط دوم\nخط سوم"
    assert "\x00" not in cleaned
    assert "\r" not in cleaned


def test_validate_rejects_documents_over_the_budget() -> None:
    with pytest.raises(instructions.InstructionsError) as excinfo:
        instructions.validate("x" * (instructions.MAX_INSTRUCTIONS_CHARS + 1))

    assert excinfo.value.status_code == 413


def test_resolve_prefers_custom_principles_and_falls_back_to_the_file() -> None:
    custom, is_custom = instructions.resolve(AgentSettings(instructions="  # قانون من  "))
    assert is_custom is True
    assert custom == "# قانون من"

    blank, blank_custom = instructions.resolve(AgentSettings(instructions="   \n  "))
    assert blank_custom is False
    assert blank == instructions.default_instructions()

    empty, _ = instructions.resolve(None)
    assert empty == instructions.default_instructions()


def test_prompt_block_is_bounded_and_labelled() -> None:
    block = instructions.prompt_block(AgentSettings(instructions="y" * 10_000))

    assert block.startswith("Operating principles")
    assert len(block) <= len("Operating principles (follow them strictly):\n") + instructions.PROMPT_CHARS
    assert len(block) < 10_000


def test_summary_reports_both_layers() -> None:
    summary = instructions.summary(AgentSettings(instructions="# سفارشی"))

    assert summary["content"] == "# سفارشی"
    assert summary["is_default"] is False
    assert DEFAULT_MARKER in summary["default_content"]
    assert summary["max_chars"] == instructions.MAX_INSTRUCTIONS_CHARS


def test_settings_model_bounds_the_instructions_field() -> None:
    with pytest.raises(ValidationError):
        AgentSettings(instructions="x" * (instructions.MAX_INSTRUCTIONS_CHARS + 1))


def test_system_prompt_carries_the_effective_principles() -> None:
    actor = AgentActor(tier=AgentTier.USER)

    custom_prompt = _system_prompt(AgentSettings(instructions="# فقط همین قانون"), actor, [])
    assert "# فقط همین قانون" in custom_prompt
    assert DEFAULT_MARKER not in custom_prompt

    default_prompt = _system_prompt(AgentSettings(), actor, [])
    assert DEFAULT_MARKER in default_prompt
    # Tool list and grounding rules survive next to the principles.
    assert "Available tools for this account" in default_prompt
    assert "Answer only from the knowledge context" in default_prompt


def test_system_prompt_keeps_extra_operator_notes() -> None:
    settings = AgentSettings(system_prompt_extra="Always mention the support channel.")

    prompt = _system_prompt(settings, AgentActor(tier=AgentTier.USER), [])

    assert "Always mention the support channel." in prompt
    assert DEFAULT_MARKER in prompt
