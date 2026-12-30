from enum import StrEnum


class ErrorCode(StrEnum):
    """The complete client-facing registry of the `code` field, including the codes only
    the nginx error pages (`infra/nginx/error_pages.inc`) produce."""

    INTERNAL_ERROR = "internal_error"
    INFRASTRUCTURE_ERROR = "infrastructure_error"
    SERVICE_UNAVAILABLE = "service_unavailable"
    VALIDATION_ERROR = "validation_error"
    UNAUTHORIZED = "unauthorized"
    TOKEN_EXPIRED = "token_expired"  # nosec B105
    FORBIDDEN = "forbidden"
    PERMISSION_DENIED = "permission_denied"
    CSRF_FAILED = "csrf_failed"
    USER_BLOCKED = "user_blocked"
    USER_NOT_VERIFIED = "user_not_verified"
    INVALID_CREDENTIALS = "invalid_credentials"
    NOT_FOUND = "not_found"
    ALREADY_EXISTS = "already_exists"
    INVALID_REFERENCE = "invalid_reference"
    IN_USE = "in_use"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    RATE_LIMITED = "rate_limited"
    INVALID_QUERY = "invalid_query"
    PROCESSING_ERROR = "processing_error"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    # Only from the nginx error pages, never from the application.
    BAD_REQUEST = "bad_request"
    URI_TOO_LONG = "uri_too_long"
    MISDIRECTED_REQUEST = "misdirected_request"
    BAD_GATEWAY = "bad_gateway"
    GATEWAY_TIMEOUT = "gateway_timeout"
