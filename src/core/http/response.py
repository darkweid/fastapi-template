import codecs
from dataclasses import dataclass
from email.message import Message
import json as jsonlib

from multidict import CIMultiDictProxy


def _charset(headers: CIMultiDictProxy[str]) -> str:
    message = Message()
    message["Content-Type"] = headers.get("Content-Type", "")
    charset = message.get_content_charset()
    if charset is None:
        return "utf-8"
    try:
        return codecs.lookup(charset).name
    except LookupError:
        return "utf-8"


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """An answer already read off the wire, so no caller holds a connection."""

    status: int
    headers: CIMultiDictProxy[str]
    body: bytes

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def text(self) -> str:
        """Decoded with the charset of Content-Type, or UTF-8; undecodable bytes are
        replaced."""
        return self.body.decode(_charset(self.headers), errors="replace")

    def json(self) -> object:
        """Raises ValueError on a body that is not JSON, RecursionError on one nested
        too deep."""
        return jsonlib.loads(self.body)

    def json_or_none(self) -> object:
        """None for an unreadable body: the status decides the failure class."""
        try:
            return self.json()
        except (ValueError, RecursionError):
            return None
