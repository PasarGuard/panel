"""Operating principles of the panel agent.

The agent's rules live in a Markdown file (``prompts/agent-principles-fa.md``) so operators can
read, review and replace them without touching code. Whatever sits in the panel settings
(``agent.instructions``) wins; an empty value means "use the file shipped with this version".
Every channel - the HTTP API, the Telegram bot and the landing page - goes through the same
runtime, so a single source of truth applies to all of them.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from app.agent.text import strip_control, truncate
from app.models.settings import AgentSettings
from app.utils.logger import get_logger

logger = get_logger("agent-instructions")

PROMPTS_DIRECTORY = Path(__file__).resolve().parent / "prompts"
DEFAULT_FILENAME = "agent-principles-fa.md"
DEFAULT_INSTRUCTIONS_PATH = PROMPTS_DIRECTORY / DEFAULT_FILENAME

MAX_INSTRUCTIONS_CHARS = 20_000
# Only this much of the document is placed in the model prompt, keeping room for knowledge/tools.
PROMPT_CHARS = 6_000


class InstructionsError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@lru_cache(maxsize=1)
def default_instructions() -> str:
    """The principles file that ships with the panel (Persian by default)."""
    try:
        return sanitize(DEFAULT_INSTRUCTIONS_PATH.read_text(encoding="utf-8"))
    except OSError as exc:  # pragma: no cover - a broken installation
        logger.error(f"Cannot read the default agent principles: {exc}")
        return ""


def sanitize(value: str | None) -> str:
    """Normalise newlines and drop control characters that would corrupt a prompt."""
    text = strip_control(value or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def validate(value: str | None) -> str:
    """Sanitise operator supplied principles and enforce the size budget."""
    text = sanitize(value)
    if len(text) > MAX_INSTRUCTIONS_CHARS:
        raise InstructionsError(
            f"Instructions are longer than {MAX_INSTRUCTIONS_CHARS} characters",
            status_code=413,
        )
    return text


def resolve(settings: AgentSettings | None) -> tuple[str, bool]:
    """Return ``(text, is_custom)`` for the principles that are currently in force."""
    custom = sanitize(getattr(settings, "instructions", "") or "")
    if custom:
        return custom, True
    return default_instructions(), False


def prompt_block(settings: AgentSettings | None) -> str:
    """The fragment appended to every system prompt, or ``""`` when nothing is configured."""
    text, _ = resolve(settings)
    if not text:
        return ""
    return "Operating principles (follow them strictly):\n" + truncate(text, PROMPT_CHARS)


def summary(settings: AgentSettings | None) -> dict[str, object]:
    """Small, API friendly description of the current principles."""
    text, is_custom = resolve(settings)
    return {
        "content": text,
        "is_default": not is_custom,
        "default_content": default_instructions(),
        "max_chars": MAX_INSTRUCTIONS_CHARS,
        "prompt_chars": PROMPT_CHARS,
    }
