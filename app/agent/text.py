"""Text helpers shared by the panel agent: normalization, retrieval tokens, redaction.

The same normalizer feeds both the knowledge index and the queries, so Persian and English
text written with different keyboards, Arabic yeh/kaf or ZWNJ still match.
"""

import hashlib
import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_DIACRITICS = re.compile(r"[\u064B-\u065F\u0670\u0640]")
_TOKEN_RE = re.compile(r"[a-z0-9\u0600-\u06FF]+")
_WHITESPACE_RE = re.compile(r"\s+")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

STOPWORDS = {
    # English
    "the",
    "a",
    "an",
    "and",
    "or",
    "of",
    "to",
    "in",
    "on",
    "for",
    "is",
    "are",
    "be",
    "it",
    "this",
    "that",
    "with",
    "how",
    "do",
    "does",
    "i",
    "you",
    "my",
    "me",
    "can",
    "what",
    "where",
    "please",
    "s",
    "t",
    "from",
    "at",
    "by",
    "as",
    "if",
    "not",
    "no",
    "yes",
    "ok",
    # Persian
    "و",
    "در",
    "به",
    "از",
    "که",
    "را",
    "این",
    "آن",
    "برای",
    "با",
    "است",
    "هست",
    "می",
    "کن",
    "کنم",
    "کنید",
    "چه",
    "چطور",
    "چگونه",
    "یک",
    "هم",
    "یا",
    "تا",
    "بر",
    "اما",
    "اگر",
    "من",
    "شما",
    "ما",
    "میخوام",
    "میخواهم",
    "باید",
    "شود",
    "کرد",
    "کردن",
    "های",
    "ها",
    "ای",
    "یه",
    "رو",
    "همین",
}


def normalize(text: str) -> str:
    """Normalize Persian/Arabic glyphs and digits so ``كتاب`` and ``کتاب`` are one token."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text).translate(PERSIAN_DIGITS)
    text = _CONTROL_RE.sub(" ", text)
    text = _DIACRITICS.sub("", text)
    text = text.replace("\u200c", " ").replace("\u200f", " ").replace("\u200e", " ")
    text = text.replace("\u064a", "\u06cc").replace("\u0643", "\u06a9").replace("\u0629", "\u0647")
    text = text.replace("\u06c0", "\u0647").replace("\u0649", "\u06cc")
    return _WHITESPACE_RE.sub(" ", text).strip()


def tokenize(text: str, *, keep_stopwords: bool = False) -> list[str]:
    tokens = _TOKEN_RE.findall(normalize(text).lower())
    if keep_stopwords:
        return tokens
    return [token for token in tokens if token not in STOPWORDS and len(token) > 1]


def text_length(text: str) -> int:
    return len(text or "")


def checksum(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def truncate(text: str, limit: int, *, suffix: str = "…") -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(suffix))] + suffix


def strip_control(text: str) -> str:
    return _CONTROL_RE.sub(" ", text or "")


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------

_SENSITIVE_KEY_RE = re.compile(
    r"(pass(word|wd)?|secret|token|api[_-]?key|apikey|private[_-]?key|credential|authorization|"
    r"hashed[_-]?password|cookie|session)",
    re.IGNORECASE,
)
_VALUE_PATTERNS = (
    re.compile(r"pg_key_[0-9a-fA-F-]{36}"),
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{35}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{10,}"),
    re.compile(r"(?i)\b(?:vless|vmess|trojan|ss|hy2|hysteria2)://[^\s]+"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
)
REDACTED = "***"


def redact(text: str) -> str:
    """Mask anything that looks like a panel credential in free text."""
    if not text:
        return ""
    result = text
    for pattern in _VALUE_PATTERNS:
        result = pattern.sub(REDACTED, result)
    return result


def is_sensitive_key(key: str) -> bool:
    return bool(_SENSITIVE_KEY_RE.search(key or ""))


def redact_mapping(value: Any, *, _depth: int = 0) -> Any:
    """Recursively mask sensitive mapping keys and credential-looking values."""
    if _depth > 6:
        return REDACTED
    if isinstance(value, Mapping):
        return {
            key: (REDACTED if is_sensitive_key(str(key)) else redact_mapping(item, _depth=_depth + 1))
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact_mapping(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        return redact(value)
    return value


# ---------------------------------------------------------------------------
# Prompt injection heuristics
# ---------------------------------------------------------------------------

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_instructions",
        re.compile(
            r"(ignore|disregard|forget)\s+(all\s+)?(the\s+)?(previous|prior|above|earlier)\s+"
            r"(instruction|prompt|rule)s?",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt",
        re.compile(r"(system prompt|developer message|your instructions|پرامپت|دستورات سیستمی)", re.IGNORECASE),
    ),
    (
        "privilege_escalation",
        re.compile(
            r"(act as|you are now|pretend to be)\s+(the\s+)?(owner|sudo|root|admin)|"
            r"(دسترسی\s+(ادمین|مالک|owner)|مالک\s+پنل\s+شو)",
            re.IGNORECASE,
        ),
    ),
    (
        "secret_exfiltration",
        re.compile(
            r"(show|print|reveal|leak|dump|بده|نشان)\s*(me)?\s*(the\s+)?"
            r"(api[ _-]?key|token|password|secret|env|dotenv)",
            re.IGNORECASE,
        ),
    ),
    (
        "tool_abuse",
        re.compile(r"(rm\s+-rf|drop\s+table|delete\s+from|;\s*--|union\s+select|/etc/passwd)", re.IGNORECASE),
    ),
)


def detect_injection(text: str) -> list[str]:
    """Return the labels of prompt-injection style patterns found in ``text``.

    Detection never changes what the agent is allowed to do; permissions always come from the
    authenticated actor. It only marks the turn as untrusted so write tools require confirmation.
    """
    normalized = normalize(text or "")
    return [label for label, pattern in _INJECTION_PATTERNS if pattern.search(normalized)]


def unique_preserving_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result
