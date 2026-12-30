from unittest.mock import AsyncMock

from src.core.auth.send_throttle import ThrottleSlot

SLOT = ThrottleSlot("throttle:key", "owner")


class FakeEmailNotifier:
    def __init__(self) -> None:
        self.send = AsyncMock(return_value=SLOT)
        self.release_throttle = AsyncMock()
