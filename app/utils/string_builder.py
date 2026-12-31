from collections.abc import Iterable


class StringBuilder:
    """Accumulate text fragments and join them in a single operation."""

    __slots__ = ("_parts",)

    def __init__(self, parts: list[str] | None = None) -> None:
        """Use the supplied list directly when it is also needed by the caller."""
        self._parts = [] if parts is None else parts

    def append(self, value: str) -> None:
        self._parts.append(value)

    def extend(self, values: Iterable[str]) -> None:
        self._parts.extend(values)

    def build(self, separator: str = "") -> str:
        return separator.join(self._parts)

    def build_and_clear(self, separator: str = "") -> str:
        result = self.build(separator)
        self.clear()
        return result

    def clear(self) -> None:
        self._parts.clear()
