# Refresh Token Rotation Flow

This document describes how refresh token rotation works step by step. The cookie
transport described below only affects the *shape* of the response and where the
client must present the token; rotation and reuse detection work the same regardless
of transport.

## Transport: cookie vs body

`login`, `login/refresh` and `logout` accept an `X-Token-Transport` request header
(`src/core/auth/token_transport.py`), resolved by `get_token_transport`:

- Absent or `cookie` (the default) — the response's `refresh_token` field is
  stripped, the refresh token is instead written to an httponly cookie, and the
  response's `csrf_token` field is populated with the value the client must echo.
  This is the browser path.
- `body` — no `Set-Cookie` header is written at all, the refresh token stays in the
  JSON body, and `csrf_token` stays `null`. Native mobile/desktop clients that
  manage their own token storage send this.

A refresh whose token came from the cookie answers with the cookie transport
whatever the header says (`get_refresh_transport`): a script injected into the page
can read the CSRF cookie and send the header, and a body answer would hand it the
refresh token that `httponly` keeps from it.

The header only decides how the *response* is shaped. It has no effect on how an
*incoming* refresh token is read: `read_refresh_credentials`
(`src/core/auth/credentials.py`) always checks the realm's refresh cookie first and
the `Authorization` header second, and CSRF (see below) is verified whenever the
token actually came from the cookie. A client cannot skip the CSRF check by sending
`X-Token-Transport: body` on a request that still carries the cookie — the source of
the token is a fact about the request, not a client-declared transport.

`TokenCookieResponder` (`src/core/auth/cookies.py`) owns both cookies. Cookie names
are derived from the auth realm that issued them (`user`, here — see
[docs/readme/auth-realms.md](../../../readme/auth-realms.md) for what a realm is):

| Cookie | Name | `httponly` | `path` | Purpose |
|---|---|---|---|---|
| Refresh token | `user_refresh_token` | yes | `/v1/users/auth/login/refresh` | Carries the refresh token; never readable from JS. |
| CSRF token | `user_csrf_token` | no | `/` | Carries the CSRF signature (see below); read by client-side JS and echoed back in a header. |

The two paths differ deliberately, and a test asserts that they do. The refresh
cookie is scoped to the refresh route, so the browser never attaches it to ordinary
API calls. The CSRF cookie must be site-wide: per RFC 6265 path matching,
`document.cookie` only exposes cookies whose `Path` is a prefix of the current
document's path, so an SPA served at `/` cannot see a cookie scoped to
`/v1/users/auth/login/refresh` — and a double-submit token the client cannot read
turns every refresh into an unconditional 403. Widening the CSRF cookie's path costs
nothing: it holds an HMAC that is useless without the httponly refresh cookie.

Both cookies share the `max_age`, `domain`, `secure` and `samesite` policy from
`CookieConfig` (`src/main/config.py`; see the four `COOKIE_*`/`CSRF_SECRET_KEY`
settings in `README.md`). `logout` calls `TokenCookieResponder.clear`, which expires
both cookies at their respective paths; this is a no-op for a client that never
received them (`body` transport).

Logout authenticates through `get_logout_identity`, which verifies the access token's
signature, issuer and audience but not its `exp`, and answers `None` rather than raising when it cannot
identify a session. Every other endpoint rejects an expired token, but logout cannot
afford to: the refresh cookie is scoped to the refresh route and never reaches
`/logout`, and a browser cannot drop an httponly cookie on its own — so a rejected
logout would leave the client holding a session it can neither use nor clear. The
token must be the newest access token of a live session: its `jti` must equal the
session's `user:latest-access:<user_id>:<session_id>` key, which rotation rewrites and
every wipe deletes. A signature outlives its session, and an old token must not be able
to order a wipe of the sessions its subject opened since. A request whose token is missing, forged or names
an ended session still gets its cookies expired; it simply revokes nothing
server-side. The same goes for an access token that is no longer the session's newest
one: the session stays alive, so a client refreshes before a plain logout. The
exception is `terminate_all_sessions`: such a request answers 401 and keeps the cookies,
because a success would tell the user that their other devices were signed out. The
client refreshes and sends it again.

## CSRF: stateless signed double submit

Because the refresh cookie is httponly, a same-site form or script cannot read it —
but a browser still attaches it automatically to any request to the cookie's path,
which is exactly the cross-site-request-forgery risk a double-submit cookie defends
against. The scheme (`src/core/auth/csrf.py`) is stateless — no server-side CSRF
storage:

- On login/refresh, the server computes
  `csrf_token = hmac_sha256(CSRF_SECRET_KEY, refresh_token)` and returns it twice:
  as the readable `user_csrf_token` cookie (alongside the httponly
  `user_refresh_token` cookie) and as the `csrf_token` field of the JSON body.
- The client echoes that value back in the `X-CSRF-Token` request header on the next
  refresh call. Where it obtains the value depends on the deployment:
  - **Same-origin SPA** — read `csrf_token` from `document.cookie`, or take it from
    the login/refresh response body. Both work.
  - **Cross-origin SPA** (`COOKIE_SAMESITE=none`) — the body field is the only
    option. A JS client cannot read a cookie belonging to the API origin, at any
    path; the browser still *sends* it, which is all the server needs.
  - **Native client** (`X-Token-Transport: body`) — not applicable. No cookies are
    written, `csrf_token` in the body stays `null`, and no CSRF check runs because
    the refresh token arrives in the `Authorization` header.
- `TokenCookieResponder.verify_csrf` recomputes the HMAC from the refresh token
  actually presented and compares it against the header with `hmac.compare_digest`.
  A missing or mismatched header raises `CsrfFailedError` (403, `csrf_failed`); both
  failure modes produce the same message, so a caller can't learn which half of the
  pair was wrong.
- Binding the signature to the specific refresh token means rotation automatically
  retires the old CSRF token — there is nothing to invalidate separately.

The check applies **only** to a refresh token that arrived via cookie
(`verify_csrf`, built for the user realm by `build_realm_auth` in
`src/core/auth/dependencies.py` and re-exported from `src/user/auth/dependencies.py`,
short-circuits when `credentials.from_cookie` is `False`). A native client sending
the refresh token in
the `Authorization` header needs no CSRF token: browsers do not attach arbitrary
headers to cross-site requests, so there is nothing for a forged request to replay.

**Status codes on refresh:** no refresh credentials found at all (no cookie, no
`Authorization` header) → 401 (`UnauthorizedException`); credentials present but the
CSRF check fails → 403 (`CsrfFailedError`, `csrf_failed`).

## 1) Token issuance (login)
- `LoginUserUseCase` calls `issue_session_pair` (`src/core/auth/session_issuance.py`),
  which generates a new `session_id` for the session and issues both tokens from it -
  one id shared by both, so the pair cannot drift apart.
- `create_access_token` issues an access token with `mode=access_token`, `jti`, `session_id` and stores `jti` in Redis under `user:access:<user_id>:<session_id>` with TTL = `ACCESS_TOKEN_EXPIRE_MINUTES`.
- `create_refresh_token` issues a refresh token with `mode=refresh_token`, `jti`, `session_id` and stores `jti` under `user:refresh:<user_id>:<session_id>` with TTL = `REFRESH_TOKEN_EXPIRE_MINUTES`.
- The `user:` prefix is the realm's Redis key namespace (`AuthRealm.keys`,
  `src/core/auth/redis_keys.py`) - every key this flow touches carries it, so a
  second realm (staff, partner, ...) can never collide with these keys.

## 2) Incoming refresh request
- Endpoint `POST /v1/users/auth/login/refresh` resolves the refresh token via `get_refresh_credentials` (cookie first, `Authorization` header second — see "Transport: cookie vs body" above), runs the CSRF gate (`verify_csrf`) when the token came from the cookie, then uses `get_access_by_refresh_token` to decode the token.
- Dependency order on the route matters and is pinned by a test. `verify_csrf` is declared as a route-level dependency *between* the IP-based rate limiter (300 per 15 minutes) and the session-scoped one (30 per 15 minutes), because the session-scoped limiter's identifier (`get_session_id_from_refresh_token`) reads and verifies the refresh cookie. Were CSRF checked later, a forged cross-site request would consume the victim's refresh budget — and could reach reuse detection — before being rejected with 403.
- `verify_jti` (`src/core/auth/credentials.py`):
  - Strips `Bearer` prefix if present and decodes JWT with the realm's secret (`JWT_USER_SECRET_KEY` for this realm) through `decode_token`, which also checks `iss` and `aud`.
  - Extracts `jti`, `mode`, `sub` (user_id), `session_id`.
  - Reads the live JTI, `user:<mode_without_suffix>:<user_id>:<session_id>`. Equal to the token's: the token passes. Missing (the session has ended), or an access token that differs: 401 (“Token invalidated or expired”).
  - A refresh token that differs was rotated out. `user:used:<user_id>:<jti>`, inside `REFRESH_TOKEN_REUSE_GRACE_SECONDS` and naming the live JTI as its successor, lets it through to rotation, which answers that pair again (the client lost the answer). Otherwise the session ends and the answer is 401 (“Token reuse detected”).
- Dependency returns `(user, payload)` to the use case.

## 3) Domain checks before rotation
- `RefreshAccessUseCase` (`src/core/auth/usecases/refresh_access.py`) is realm-generic:
  it receives the principal and runs whatever `admission` callable its provider
  injected - for the user realm, `get_refresh_access_use_case`
  (`src/user/auth/usecases/refresh_access.py`) supplies `ensure_can_use_session`
  (`src/user/policies.py`). Unlike login, the caller already proved possession of a
  valid refresh token, so the real reason is reported instead of being masked:
  - If blocked → `UserBlockedError` (403, `user_blocked`).
  - If not verified → `UserNotVerifiedError` (403, `user_not_verified`).
- A denial is logged with the subject id (not an email - realm-generic code cannot
  assume one exists) and re-raised before any rotation happens.

## 4) Rotation execution
- `rotate_session_tokens` (`src/core/auth/tokens.py`):
  - Picks the replacement pair - a new `jti` and expiry instant for a refresh and an access token of the same `session_id` - and signs whichever pair the rotation answers, both naming the old token's subject.
  - `execute_token_rotation` runs one Lua script over `user:refresh:<user_id>:<session_id>`, `user:used:<user_id>:<jti>`, `user:access:<user_id>:<session_id>`, `user:sessions:<user_id>` and `user:latest-access:<user_id>:<session_id>`.
    - It judges the token again in the order of `verify_jti`, since two requests may both have passed that check.
    - If the refresh key is missing → `INVALID`, error “Token invalidated or expired”.
    - If the live JTI differs, and `used` is inside the grace window and names it as the successor → `REPLAY`: the caller signs that pair again, nothing is written.
    - If the live JTI differs otherwise (no marker, a stale one, the pair already rotated on, no readable pair) → `REUSED`: end the session, error “Token reuse detected”.
    - Otherwise (`OK`): set `user:used:<user_id>:<jti>` to the rotation instant (Redis server clock) and the new pair's jtis and expiry instants, as JSON, store the new refresh and access jtis with their TTLs, record the access jti as `user:latest-access:<user_id>:<session_id>` (TTL: the refresh lifetime), refresh the session's entry in the index, and return `OK`.
    - The marker lives for `REFRESH_TOKEN_REUSE_GRACE_SECONDS`, and with 0 none is written: a live JTI that differs is proof enough of reuse, so the marker only serves the replay.
  - Registering the new pair inside the script is what makes a session wipe (password change, logout everywhere) reliable: a wipe either finds the new keys in the index or leaves the old refresh key gone, so the rotation answers `INVALID`. Written in later round-trips, the pair could land after the wipe and survive it.

## 5) Response
- The use case returns both new tokens (`TokenModel`); the router then passes them through `TokenCookieResponder.apply` with the transport `get_refresh_transport` resolved, which either writes the refresh cookie and strips it from the body (`cookie`) or leaves the body untouched (`body`).

## 6) Invalidation helpers
- `invalidate_all_sessions` (`src/core/auth/token_helpers.py`) walks the realm's `user:sessions:<user_id>` index (ZSET scored by refresh expiry) and deletes every indexed session's `user:access:`, `user:refresh:` and `user:latest-access:` keys; `user:used:*` markers are left to their TTL - the refresh keys are gone, so a replay cannot rotate. Password change, password reset and logout everywhere call it; a detected reuse ends only the token's own session through `invalidate_session`. It is realm-generic: it takes the realm's key namespace as an argument, so it can wipe a session index for any realm, not only this one.
