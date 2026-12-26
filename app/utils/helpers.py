import html
import re
from datetime import UTC, datetime as dt, timezone as tz
from string import Formatter

from pydantic import ValidationError


def yml_uuid_representer(dumper, data):
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(data))


def fix_datetime_timezone(value: dt | int | str):
    if isinstance(value, dt):
        # If datetime is naive (no timezone), assume it's UTC
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value  # Already has timezone info
    elif isinstance(value, int):
        # Timestamp will be assume it's UTC
        try:
            return dt.fromtimestamp(value, tz=UTC)
        except OverflowError, OSError, ValueError:
            raise ValueError("timestamp is out of range")
    elif isinstance(value, str):
        # SQLite strftime returns naive ISO strings; treat them as UTC.
        parsed = dt.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed

    raise ValueError("input can be datetime or timestamp")


def ensure_datetime_timezone(value: dt | int | str, default_tz: tz = UTC) -> dt:
    """
    Ensures datetime has timezone info WITHOUT converting to UTC.

    Args:
        value: Input datetime, timestamp, or ISO string
        default_tz: Timezone to use if input is naive (default: UTC)

    Returns:
        Timezone-aware datetime preserving original timezone
    """
    if isinstance(value, dt):
        # If datetime is naive, add default timezone
        if value.tzinfo is None:
            return value.replace(tzinfo=default_tz)
        # If datetime has timezone, KEEP IT (don't convert to UTC)
        return value
    elif isinstance(value, int):
        # Timestamp assumed to be UTC
        return dt.fromtimestamp(value, tz=default_tz)
    elif isinstance(value, str):
        # Parse ISO string
        parsed = dt.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=default_tz)
        return parsed

    raise ValueError("input can be datetime, timestamp, or ISO string")


def format_validation_error(error: ValidationError) -> str:
    return "\n".join([e["loc"][0].replace("_", " ").capitalize() + ": " + e["msg"] for e in error.errors()])


def escape_tg_html(list: tuple[str]) -> tuple[str]:
    """Escapes HTML special characters for the telegram HTML parser."""
    return tuple(html.escape(text) for text in list)


def escape_ds_markdown(text: str) -> str:
    """Escapes markdown special characters for Discord."""
    # Other characters like >, |, [, ], (, ) are often handled by Discord's parser
    # or are part of specific markdown constructs (e.g., links, blockquotes)
    # that might not need general escaping.
    escape_chars = r"[*_`~]"
    return re.sub(escape_chars, r"\\\g<0>", text)


def escape_ds_markdown_list(list: tuple[str]) -> tuple[str]:
    """Escapes markdown special characters for Discord."""
    return tuple(escape_ds_markdown(text) for text in list)


# None of these belongs in a host address or URL prefix, and subscription pages print those values
# inside HTML attributes and scripts, where any of them could break out of the markup.
_MARKUP_UNSAFE_CHARS = frozenset("<>\"'`\\")


def has_markup_unsafe_chars(value: str) -> bool:
    """Returns True if value contains a quote, angle bracket, backtick, backslash, whitespace or control character."""
    return any(char in _MARKUP_UNSAFE_CHARS or char.isspace() or not char.isprintable() for char in value)


# Largest width or precision a host format field may use. str.format_map builds the padded result before anything
# can check its size, so "{USERNAME:>1000000000}" would allocate a gigabyte on save and on every subscription render.
MAX_FORMAT_SPEC_NUMBER = 256


def has_balanced_braces(value: str) -> bool:
    """Returns False for text such as ``Welcome :}``. It is never formatted, only shown as it is."""
    try:
        list(Formatter().parse(value))
    except ValueError:
        return False
    return True


def has_oversized_format_spec(value: str) -> bool:
    """Returns True if a format field in value has a width or precision above MAX_FORMAT_SPEC_NUMBER, or a nested
    field (``{USERNAME:>{PAD}}``) whose size is only known when it renders."""
    try:
        specs = [spec for _, field, spec, _ in Formatter().parse(value) if field is not None and spec]
    except ValueError:
        # Unbalanced braces: str.format_map formats every field before the stray brace, and only then fails
        return True
    for spec in specs:
        if "{" in spec:
            return True
        for number in re.findall(r"\d+", spec):
            digits = number.lstrip("0")
            if len(digits) > len(str(MAX_FORMAT_SPEC_NUMBER)) or int(digits or "0") > MAX_FORMAT_SPEC_NUMBER:
                return True
    return False
