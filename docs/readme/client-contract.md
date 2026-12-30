# What a Client Must Know

For whoever writes the front end or a mobile client. The routes themselves are in the
interactive docs at `/docs`.

## Error responses

Every error, from the application and from nginx alike, has one flat shape:

```json
{"code": "invalid_credentials", "message": "Incorrect email or password."}
```

- `code` is a stable key from `ErrorCode` (`src/core/errors/codes.py`). Build translations
  on it, never on `message`, which is an English text for developers.
- 422 also carries `"errors": [{"field": "...", "message": "..."}]`, the first 100 of
  them.
- 429 also carries `"retry_after"` in seconds, repeated in the `Retry-After` header. Nginx
  answers the same to a client over its
  [flood limits](security.md#nginx-hardening).
- 413 `payload_too_large`: a request body is at most 1 MiB, a file upload 20 MiB by default
  (`S3_MAX_UPLOAD_SIZE_BYTES`).
- A body that stalls for 60 seconds gets no answer: Nginx closes the connection. A client
  that reaches the application directly gets 408 instead, when the body has not arrived in
  full within 10 seconds, or an upload within 60.
- 503 `service_unavailable`: with a `Retry-After` header the server is out of room for
  request bodies; send the request again after that many seconds.
- 401 `token_expired` from the refresh endpoint means the session is over: send the user
  to sign in. A retry of the refresh would loop.
- Sign-in answers `invalid_credentials` for every reason: a wrong password, an unknown
  address, a blocked or unverified account.

`X-Request-ID` on every response names the request in the server's logs; show it with an
error the user may report.

## Signing in and refreshing

`POST /v1/users/auth/login` answers with an access token in the body. The client sends it
as `Authorization: Bearer <token>`. How the refresh token travels depends on the client:

- A browser gets it as an httponly cookie. To refresh, it calls
  `POST /v1/users/auth/login/refresh` with credentials included and the CSRF token in the
  `X-CSRF-Token` header. The token is the `csrf_token` field of the last sign-in or refresh
  answer; a page on the API's own origin may also read it from the `user_csrf_token`
  cookie.
- A native client sends `X-Token-Transport: body` on sign-in and refresh. The refresh token
  is then in the body, no cookie is set, and the client presents it as
  `Authorization: Bearer <refresh token>`, without a CSRF token.

Each refresh replaces both tokens. Presenting an old refresh token again ends the session,
except for a short window after a lost answer, so a client runs one refresh at a time.
Sign out with the session's newest access token, expired or not: with an older one a plain
sign-out only clears the cookies, and `terminate_all_sessions` answers 401.
[REFRESH_TOKEN_IMPLEMENTATION.md](../src/user/auth/REFRESH_TOKEN_IMPLEMENTATION.md) has
the whole protocol, and [bootstrap.md](bootstrap.md#auth-cookies) the settings for a front
end on another origin.

## Pages the mails link to

Verification and password-reset mails link to the front end, at `PUBLIC_BASE_URL` plus
`EMAIL_VERIFY_PATH` or `PASSWORD_RESET_PATH`, with `?token=...`. The address never comes
from the request: a forged `Host` would otherwise send a genuine mail that points at an
attacker's domain.

Each page reads the token from its URL, asks for a password and calls the API with
`{"token": "...", "password": "..."}`:

| Page | Call | Password |
|---|---|---|
| Verification | `POST /v1/users/auth/verify` | the one chosen at registration |
| Reset | `PUT /v1/users/auth/password/reset/confirm` | the new one |

Verification asks for the password because anyone can register somebody else's address, so
the link alone must not activate the account. It is a POST because the token is a
credential, and a GET would leave it in access logs, proxy caches and the `Referer`
header.

The verification page handles two answers besides success:

- 400 `invalid_credentials`: a wrong password. The link still works, so let the user try
  again.
- 200 `{"success": false}`: the link is invalid, expired or used. Offer a new one through
  `POST /v1/users/auth/verification-email`.

Link that page to the password reset as well. A reset verifies the account too, so it is
the way in for a user who forgot the password and for the owner of an address a stranger
registered.

## Cached responses

`GET /v1/users/{user_id}` is the one cached route of the template (`@cached_route`,
`src/core/cache/decorators.py`). It answers with:

- `ETag`: send it back as `If-None-Match`; a match answers 304 without a body.
- `Cache-Control: public, no-cache`: a cache may keep the response and asks the API before
  each reuse. A route declared with `client_max_age` sends a `max-age` instead.
- `Vary: Authorization`: no cache may replay the response to a caller with other
  credentials.
- `X-Cache-Status`: `HIT` or `MISS`.

A `GET` that starts after a `PATCH /v1/users/me` has answered sees the new values, except
in the [outages listed here](security.md#when-a-stale-value-survives).

Text fields come back exactly as they were typed. Render them as plain text, never as HTML.
