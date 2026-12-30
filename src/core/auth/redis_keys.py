from src.core.utils.security import build_throttle_key


class AuthRedisKeyBuilder:
    """Every key carries the realm prefix, so a session wipe never reaches another
    realm."""

    def __init__(self, prefix: str) -> None:
        self._prefix = prefix

    def access(self, subject_id: str, session_id: str) -> str:
        return f"{self._prefix}:access:{subject_id}:{session_id}"

    def refresh(self, subject_id: str, session_id: str) -> str:
        return f"{self._prefix}:refresh:{subject_id}:{session_id}"

    def latest_access(self, subject_id: str, session_id: str) -> str:
        """The jti of the session's newest access token: the only one logout accepts
        after it expires."""
        return f"{self._prefix}:latest-access:{subject_id}:{session_id}"

    def used(self, subject_id: str, jti: str) -> str:
        return f"{self._prefix}:used:{subject_id}:{jti}"

    def sessions(self, subject_id: str) -> str:
        """ZSET of the subject's session ids, scored by refresh-lifetime expiry. A
        superset of live sessions: stale members go at the next token issuance."""
        return f"{self._prefix}:sessions:{subject_id}"

    def throttle(self, scope: str, identifier: str) -> str:
        """The identifier is hashed, so an email or a phone number never reaches SCAN,
        MONITOR or an RDB dump."""
        return f"{self._prefix}:{build_throttle_key(scope, identifier)}"

    def login_failures(self, identifier: str) -> str:
        return self.throttle("login-fail", identifier)

    def link_sends(self, purpose: str, identifier: str) -> str:
        """The mailed links of one purpose counted against one address. Whoever ends the
        live link deletes this too, or the address waits for a dead link."""
        return self.throttle(f"link-sends:{purpose}", identifier)

    def one_time(self, purpose: str, identifier: str) -> str:
        return f"{self._prefix}:{build_throttle_key(f'one-time:{purpose}', identifier)}"

    def session_key(self, mode: str, subject_id: str, session_id: str) -> str:
        """`mode` is "access_token" or "refresh_token"; `verify_jti` refuses any other."""
        if mode == "access_token":
            return self.access(subject_id, session_id)
        return self.refresh(subject_id, session_id)
