import base64
from io import BytesIO


class Base64LinkBuilder:
    """Encode newline-separated UTF-8 links as they are generated."""

    _BATCH_SIZE = 24 * 1024

    def __init__(self) -> None:
        self._pending = bytearray()
        self._encoded = BytesIO()
        self._has_links = False

    def append(self, link: str) -> None:
        if self._has_links:
            self._pending.extend(b"\n")
        self._has_links = True
        self._pending.extend(link.encode("utf-8"))
        if len(self._pending) >= self._BATCH_SIZE:
            # Only the last batch may contain Base64 padding.
            complete = len(self._pending) - len(self._pending) % 3
            with memoryview(self._pending)[:complete] as batch:
                self._encoded.write(base64.b64encode(batch))
            del self._pending[:complete]

    def build(self) -> str:
        offset = self._encoded.tell()
        try:
            self._encoded.write(base64.b64encode(self._pending))
            return self._encoded.getvalue().decode("ascii")
        finally:
            self._encoded.seek(offset)
            self._encoded.truncate()

    def clear(self) -> None:
        self._pending.clear()
        self._encoded.seek(0)
        self._encoded.truncate()
        self._has_links = False
