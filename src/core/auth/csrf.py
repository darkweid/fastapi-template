import hashlib
import hmac


def build_csrf_token(refresh_token: str, secret: str) -> str:
    """Keyed by the server secret and bound to one refresh token, so rotation retires
    it."""
    return hmac.new(
        secret.encode("utf-8"),
        refresh_token.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_csrf_token(refresh_token: str, provided: str | None, secret: str) -> bool:
    if not provided:
        return False

    expected = build_csrf_token(refresh_token, secret)
    # As bytes: compare_digest raises on non-ASCII text, which a client can
    # send.
    return hmac.compare_digest(expected.encode(), provided.encode())
