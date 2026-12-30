# Security

Overview of security mechanisms implemented in the template and the rationale behind each.

## JWT Token Architecture

`src/core/auth/tokens.py`, `src/user/auth/realm.py`, `src/main/config.py`

**Separate secret keys per token purpose:**
- `JWT_USER_SECRET_KEY` — access and refresh tokens.
- `JWT_USER_VERIFY_SECRET_KEY` — email verification tokens.
- `JWT_USER_RESET_PASSWORD_SECRET_KEY` — password reset tokens.

Key compromise is isolated: leaking the reset-password key does not allow forging access tokens. Each token carries a unique JTI (JWT ID) tracked in Redis, enabling per-token revocation.

**Why it matters:** A single shared secret is a single point of failure. Separate keys follow the principle of least privilege and limit blast radius.

**Issuer and audience:** every token, session and single-use alike, carries `iss` (`JWT_ISSUER`), `aud` (`JWT_AUDIENCE`) and `iat`, and every verification (`decode_token` in `tokens.py`) requires all three plus `exp` and `sub`, checks the issuer and refuses a token whose audience does not name this product. Two forks that happen to share a secret cannot accept each other's tokens. A token whose `aud` is a list passes when the list names this product, the shape a sign-in service shared by several products issues. Changing either value signs every live session out and voids every link already sent, and so does the deploy that introduces them: during a rolling restart old and new instances refuse each other's tokens.

## Refresh Token Rotation and Reuse Detection

`src/core/auth/rotate_refresh_token.lua`, `src/core/auth/token_helpers.py`

Every refresh request atomically (via Lua script):
1. Reads the session's live refresh JTI. With none the session has ended (`INVALID`): nothing is written and nothing is recorded as reuse.
2. A presented JTI other than the live one was rotated out. Within `REFRESH_TOKEN_REUSE_GRACE_SECONDS` (default 30, at most 60) of the rotation that consumed it, while the refresh token that rotation handed out is still the session's live one (not rotated yet), the replay is a client that lost the answer (`REPLAY`): it gets that same pair again, signed byte for byte, and nothing in Redis changes. Otherwise it is `REUSED`.
3. Marks the old JTI as used, stamped with the rotation instant and the new pair's JTIs, issue instant and expiry instants. The marker lives for the grace window only, since past it the live JTI alone tells a reuse; with a window of 0 none is written.
4. Stores the new refresh and access JTIs in place of the old pair, records the access JTI as the session's `latest-access` (the one token logout accepts), and refreshes the session's entry in the per-subject index, so a concurrent wipe of every session (password change, logout everywhere) cannot miss the new pair.

A consumed token presented again in any other case **ends its session immediately** - that session only. This detects stolen refresh tokens: an attacker replaying a token the legitimate client already rotated, or the client replaying one the attacker rotated, kills the session both hold. The subject's other sessions stay: a stolen refresh token reaches no other session, and ending them all would let anyone holding an old token sign the subject out everywhere.

A late network retry of a token the client itself already rotated on also counts as reuse and ends the session, even inside the window: the pair it would answer is gone.

The call that ends the session raises `RefreshTokenReuseError`, and the realm's `on_refresh_reuse` callback runs before the 401 goes out. The user realm's appends `user.refresh_reuse_detected` (the account, the session id, the caller's address) to the event log on a session of its own. A failure there, or no answer within 5 seconds (plus up to 2 to drop a database connection that does not respond), is reported and the answer stays 401. A token of a session that has already ended records nothing.

The window has a cost. A thief who holds the session's current refresh token and replays it inside the window gets the same pair as the owner, the next refresh token included. Repeating that after every rotation - the stolen access token going dead shows each one - the thief shares the session for as long as it lasts, undetected. Reuse detection catches only a thief who misses a window or rotates more than a window ahead of the owner. The cap on the window shortens the time a thief has after each rotation; `REFRESH_TOKEN_REUSE_GRACE_SECONDS=0` closes the hole, at the price of signing out a client that lost one answer. What ends a shared session for certain is a logout that presents the session's newest access token, or a password change.

**Why it matters:** Without reuse detection, a stolen refresh token grants indefinite access. Rotation turns most silent compromises into a detectable event; the paragraph above names the one it does not.

## Password Hashing

`src/core/utils/security.py`

- Algorithm: **Argon2** (OWASP-recommended, memory-hard), via `argon2-cffi` directly.
- Parameters: 64 MB memory, 3 iterations, 2 threads.
- Hashing and verification run off the event loop on a dedicated bounded executor (4 workers), capping concurrent Argon2 memory under request bursts.
- `needs_password_rehash()` detects outdated hash parameters; `LoginUserUseCase._rehash_if_needed()` upgrades the hash on a successful sign-in. Hashing runs outside the transaction, and the new hash is written only over the one that was verified.
- A self-service password change retires a reset link that is live at that moment. It does not stop a reset mail whose first attempt is still queued, since its link is issued later (a retry of that mail does stop), or a confirm already past its link check.

**Why it matters:** Argon2's memory-hardness makes GPU/ASIC brute-force impractical. Auto-rehash ensures that strengthening parameters takes effect without requiring users to reset passwords.

## Anti-Enumeration

`src/user/auth/usecases/login.py`, `reset_password_request.py`, `resend_verification.py`, `verify_email.py`

Sign-in, password reset and resend verification return **identical responses** regardless of whether a user exists. Registration does not: a taken email or username answers 409 `already_exists`, limited per IP. For the others:
- Login: verifies the password against a pre-computed dummy hash (`DUMMY_PASSWORD_HASH`) when the user is not found, producing constant execution time.
- Password reset and resend verification: return `success=True` even if the email is not registered or the account is blocked. A blocked account is refused before the throttle claim: nothing is claimed, sent or recorded.
- Confirming either link for a blocked account answers like an invalid token. The password reset decides on the locked row, after hashing the new password, and leaves the sessions and the login-failure counter alone.
- A password reset also verifies an unverified account, since its link reached the same mailbox a verification mail would. A blocked one stays blocked.
- Email verification takes the mailed link and the password chosen at registration. Anyone can register someone else's address with a password of their own; if the link alone were enough, the owner's click would activate an account the stranger can sign in to. The owner resets the password instead. A wrong password answers `invalid_credentials` and leaves the link usable. A token that is not live, a missing or a blocked account and an already verified one are answered before any password is hashed.

**Why it matters:** Timing and response differences let attackers enumerate valid accounts. Dummy-hash verification eliminates the timing side-channel; uniform responses eliminate the content side-channel.

## Email Masking in Logs

`src/core/utils/security.py` — `mask_email()`

All authentication flows log emails in masked form: `ab***@cd***`. Used across the login, password-reset, resend-verification and email-verification flows; registration logs the user id, and token refresh logs the subject id and never sees an email.

**Why it matters:** Unmasked emails in logs create a secondary data breach vector. Log aggregation systems, crash reporters, and monitoring dashboards are often less strictly access-controlled than the primary database.

## Rate Limiting

`src/core/limiter/depends.py`, `src/core/limiter/script.py`

Redis-backed **fixed window** counter via Lua script:
- Configurable per-endpoint limits (requests, time window); the counter and its
  TTL are set together, so a window never outlives its own limit.
- Key structure: `{prefix}:{identifier}:{endpoint_module}.{endpoint_qualname}:{times}/{window_ms}`; the last part lets one route carry two limits, a burst and an hourly one, that count apart. The identifier is the client IP by default (an IPv6 client is its /64, since one subscriber owns all of it), a user id (`get_user_id_from_access_token`) or, on the refresh route, a session id; the request path is deliberately not part of the key, since it carries ids and would give a caller a fresh budget per object.
- Addresses of a transition mechanism do not follow the /64 rule: behind NAT64 (`64:ff9b::/96`) or one Teredo server all IPv4 clients share one budget, and a 6to4 client (`2002::/16`) owns a /48, so 65,536 budgets.
- Lua script ensures atomic increment-or-reject.
- Sensitive auth routes carry their own budgets — login is a loose 5/min per IP
  (CGNAT puts many users behind one address) backed by a per-email soft throttle
  inside the use case (25 attempts / 15 min, cleared by a successful login, a
  password reset or a promotion by `make create-admin`). An attempt takes its slot
  before the password is hashed, so parallel guesses share the limit, and gives it
  back when no password was refused (a blocked account, an outage).
- Email verification accepts `POST /verify` (the token never enters URLs or logs) at
  30 / 15 min per IP. It needs no throttle per account: a password is checked only
  beside a live link, and whoever reads that mailbox can set a new password anyway.
- Refresh allows 300 / 15 min per IP and 30 / 15 min per session: a single-page app
  that keeps its access token in memory refreshes on every reload, and a whole office
  may share one address.
- Reset and verification mails are limited per address, each kind on its own
  (`src/core/auth/send_throttle.py`): one per 15 minutes, and from the fifth within
  24 hours on, one per lifetime of the mailed link. Every new link retires the
  previous one, so without the longer wait anyone could keep the owner of an
  address from using any link. A request inside the wait answers `success=True`,
  sends nothing and leaves the live link usable. The count starts over once the
  link is spent or retired: a reset or verification with a valid link, a password
  change by the signed-in owner, a promotion by `make create-admin`. Each needs the
  mailbox, the password or the server, so asking for mails never resets the count.
  The cleanup of unverified accounts resets it too, but only after 3 days, longer
  than the 24 hours the count covers.

**In-memory fallback** activates on Redis failure:
- `src/core/limiter/fallback.py`, a dictionary per process under the same keys.
- Capped at 100,000 windows (~35 MB per process with IPv6 keys); at capacity the
  window that ends first makes room.
- A call removes at most 100 expired windows, so its cost does not grow with
  their number.
- State transitions (degraded/recovered) reported to Sentry with a constant
  message; the component and the error class are tags. Recovery only at
  an admitted call: a full Redis (`OOM`) still answers the reads a refused
  call makes, so only a call whose window write succeeds proves it recovered.
  That call closes the incident only after a minute without a failure, so a
  Redis at the edge of `maxmemory` that flaps faster than once a minute is one
  incident, not one per flap.

**Why it matters:** Rate limiting is the first line of defense against brute-force, credential stuffing, and abuse. The fallback ensures protection continues during Redis outages instead of silently disabling.

## Session Management

`src/core/auth/redis_keys.py`, `src/core/auth/realm.py`, `src/core/auth/token_helpers.py`

Sessions are Redis-backed with a key structure: `{realm}:{token_type}:{user_id}:{session_id}`.
The realm prefix (`AuthRealm`, `src/user/auth/realm.py` for the user realm) namespaces every
auth key so a second principal class (staff, partner) can never collide with or be wiped by
another realm's session invalidation.

- Each login creates a unique `session_id` (UUID4), enabling multi-device support.
- `invalidate_session()` — single device logout.
- `invalidate_all_sessions()` — full account logout by walking the `sessions:{user_id}` index (a ZSET scored by refresh expiry), no keyspace `SCAN`.
- Logout endpoint supports both modes via `terminate_all_sessions` flag. It accepts an expired access token, but only the newest one of a live session: its JTI must match the session's `latest-access` key, which lives as long as the refresh token and goes with every wipe. An access token a refresh has replaced, or one from an ended session, identifies nothing, so a leaked copy cannot log its subject out everywhere. Logout everywhere with such a token, or with none, answers 401 and leaves the cookies: the client refreshes and tries again. A plain logout answers 200 and clears the cookies, but the session stays alive, so a client refreshes before it logs out.

**Why it matters:** Stateless JWT alone cannot be revoked. Redis-backed JTI tracking adds revocation capability while preserving JWT's stateless verification for normal requests.

## RBAC (Role-Based Access Control)

`src/user/auth/permissions/`

Three-tier model:
- `Permission` enum — one member per action a route or a policy checks.
- `UserRole` enum — `ADMIN`, `EDITOR`, `VIEWER`.
- `ROLE_PERMISSIONS` matrix — maps each role to its allowed permissions. `VIEWER`, the role of a new account, holds none: anyone may register.
- `require_permission()` — FastAPI dependency that checks RBAC only; account admission (active + verified) is enforced by `get_current_user`.

**Why it matters:** Endpoint-level auth checks (`Depends(current_user)`) only verify identity. Permission checks verify authorization, preventing horizontal and vertical privilege escalation.

## Input Validation

`src/core/schemas.py`, `src/core/validations.py`

- All Pydantic schemas inherit from `Base` with `extra="forbid"` — unknown fields are rejected, not silently ignored.
- Strong password regex: lowercase + uppercase + digit + special character, 8-128 chars, printable ASCII only.
- Email normalization (`strip().lower()`) runs before validation via `EmailNormalizationMixin`.
- Field-specific regex patterns for names, usernames and E.164 phone numbers.

**Why it matters:** `extra="forbid"` prevents mass assignment attacks (injecting fields like `is_admin=True`). Strict regex patterns reject malformed input before it reaches business logic.

## Request Body Limits

`src/core/body_limit.py`, `src/main/presentation.py`

FastAPI reads and parses a JSON body before any dependency runs, so neither the rate limiter nor authentication protects the memory it takes: up to about 100 times the text, because `extra="forbid"` makes one validation error per unknown field. `BodyLimitMiddleware` runs before that:

- **Cap.** A body over `BODY_MAX_BYTES` (1 MiB) answers 413 `payload_too_large`. A declared length over the cap is refused unread.
- **Budget.** The bodies in work share `BODY_BUDGET_BYTES` (1 MiB) per process, first come first served, each until its response starts. A body that waits 5 seconds for its bytes answers 503 with `Retry-After`. Bodies up to 4 KB, a login among them, have a budget of their own (`SMALL_BODY_BUDGET_BYTES`, 512 KiB), so large ones never hold them back. A body without a declared length, or with `Transfer-Encoding`, is charged 1 MiB until it has arrived.
- **Slow handlers.** Two 600 KB bodies do not fit into the budget together: while a handler works on the first for more than 5 seconds, the second answers 503. A project with such routes hands the work to the task queue with only the data it needs, or raises `BODY_BUDGET_BYTES` together with the container's memory limit: under hostile bodies each process takes about 100 times the budget. FastAPI's `BackgroundTasks` and a streamed answer do not solve it: they hold no budget, but the parsed body stays in memory until they end, and 30 bodies of 1 MiB took 800 MB that way.
- **Complete bodies only.** The middleware reads the body itself, within 10 seconds (`READ_SECONDS`), and answers 408 when it is cut or too slow; the route never sees a part of it.
- **Uploads.** A route that takes a file goes into `UPLOAD_PATHS`, written as the route declares it (`"/v1/notes/{note_id}/files"`). A multipart body there may reach `S3_MAX_UPLOAD_SIZE_BYTES`, has 60 seconds to arrive (`UPLOAD_READ_SECONDS`) and takes one of `UPLOAD_SLOTS` (4 per process) instead of the budget. That costs up to 80 MB of memory for the parsed uploads and up to twice that again while handlers read their files whole. A test fails while the list and the routes that take a file differ. A file sent as the raw body, not as multipart, is always held to 1 MiB. The handler names the stored `content_type` itself, from the types it accepts: the one the client declared may be `text/html`, which a browser opens as a page on the bucket's domain. A presigned upload link is signed for one content type and one exact length, so the handler checks both before it signs.
- **Request buffering in front of the app is required.** Nginx does it by default (`proxy_request_buffering`): it passes a request on once it has all of it. Without it one client that declares a large body and sends nothing holds the budget for 10 seconds, or an upload slot for 60, and others get 503.
- **422.** The answer lists at most 100 errors and never quotes the rejected input.

**Why it matters:** a cap alone is not enough, because memory follows the sum of the bodies in work, and all of them are parsed before the first one is answered.

## SQL Injection Prevention

`src/core/database/repositories.py`, `src/core/database/filters.py`, `src/core/database/query.py`

- All database access goes through SQLAlchemy ORM — no raw SQL with user input.
- `FilterCondition` validates that filter columns exist on the model before building queries.
- `escape_like_literal()` (`src/core/database/query.py`) escapes `\`, `%`, `_` before LIKE/ILIKE operations.

**Why it matters:** ORM parameterization prevents classic SQL injection. LIKE escaping prevents a secondary vector where `%` or `_` in user input alter query semantics (e.g., `%admin%` matching unintended rows).

## Security Headers

`src/core/middleware.py`, `infra/nginx/security_headers.inc`, `infra/nginx/proxy.inc`

The application sets all six headers below. Behind Nginx, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy` and `Permissions-Policy` come from Nginx instead, which also sends them on its own error pages; `proxy.inc` hides the application's copies so each reaches the client once. `Strict-Transport-Security` and `Content-Security-Policy` come from the application only (the CSP is path-aware, relaxed for Swagger/Redoc):

| Header | Value | Purpose |
|---|---|---|
| `X-Content-Type-Options` | `nosniff` | Prevents MIME-type sniffing |
| `X-Frame-Options` | `DENY` | Prevents clickjacking |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains; preload` | Forces HTTPS for 1 year |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | Limits referrer leakage |
| `Permissions-Policy` | `camera=(), microphone=(), geolocation=()` | Disables unnecessary browser APIs |
| `Content-Security-Policy` | `default-src 'self'; frame-ancestors 'none'` | Restricts resource loading (relaxed for Swagger/Redoc paths) |

Nginx additionally sets `server_tokens off` (hides version) and `client_max_body_size 20m` (kept in sync with `S3_MAX_UPLOAD_SIZE_BYTES`; the application caps everything but uploads at 1 MiB, see [Request Body Limits](#request-body-limits)).

**Why it matters:** Headers are a zero-cost defense layer. HSTS prevents SSL stripping, CSP mitigates XSS, X-Frame-Options blocks clickjacking. Setting them in both layers keeps them on a request that reaches the app directly and on an error Nginx answers itself.

## Error Handling and Information Leakage Prevention

`src/core/middleware.py`, `src/core/errors/exceptions.py`, `src/core/errors/describe.py`

- All domain code raises project-specific exceptions (`UnauthorizedException`, `AccessForbiddenException`, etc.) — never raw `HTTPException`.
- PostgreSQL errors are mapped to safe HTTP responses: unique violation to 409 `already_exists`; a foreign key to 400 `invalid_reference` when the row it points at is missing and to 409 `in_use` when a deleted row is still referenced; others to generic 500. A deferred key fails at `COMMIT`, where the two cannot be told apart, and answers 400 with a text that names both.
- An unreachable database answers 503 `service_unavailable`: a connection that could not be opened (`do_connect` listener in `src/core/database/engine.py`), an exhausted pool, a connection lost later or silent past its limit, or SQLSTATE `08*` (`08P01` is how PgBouncer reports a failed server login and a full pool), `57P0x` (shutdown, `pg_terminate_backend`) and `53300` (no slot left). A session the server ended for idling in a transaction looks the same as a lost one. A wrong password (`28P01`), a missing (`3D000`) or dropped (`57P04`) database, a server certificate that does not verify and a statement timeout (`57014`) stay 500: retrying does not help them. An `OSError` or `TimeoutError` from SMTP or HTTP is never read as a database outage.
- An exception whose text echoes input never reaches a log or Sentry as itself: `describe_error`, `scrub` and `reportable` in `src/core/errors/describe.py` name it by class, SQLSTATE and schema objects, and every error of its chain or group with `file:line function`. A response that does not fit its model is named by its endpoint and fields. asyncpg quotes the refused value in its own message, which `hide_parameters` does not touch. A validation error's location prints only declared field names. A task whose error can quote an address raises a stand-in `from None`, and lets an error that echoes nothing through as it is (`DELIVERY_ECHOING_ERRORS` in `src/core/email_service/tasks.py`); a `types_of_exceptions` on such a task would see `ScrubbedError`.
- Tracebacks a library logs itself are scrubbed in the log record (`src/core/errors/log_scrubbing.py`): taskiq's receiver in the worker, `uvicorn.error` in the API, and in both whatever reaches the root logger, asyncio's "Task exception was never retrieved" included. The query of a WebSocket, where a browser client puts its token, is cut off uvicorn's lines.
- A failed start or stop is logged by `LifespanErrorMiddleware` with its traceback, since the server would get it as text, where no error is recognized; a failure before that, such as a wrong setting, is printed by the server.
- An error raised once the response has started (a `yield` dependency's teardown, a background task, a streaming body) passes every middleware untouched, so the server's log line and the event Sentry makes of it are the only traces of the error: `init_sentry()` always installs a `before_send` that scrubs the event, after the caller's own, log message and `extra` included. Both carry the request id, and the timing line with the same id names the path. The server closes the connection without the final chunk, which is how a client tells a cut download from a whole one.
- Caller mistakes (400 filtering, 401) are logged at `debug`, 403 and an exceeded rate limit at `info`; a reused refresh token stays a `warning`. Rate-limit log lines name the endpoint, never the key.
- Security headers are set outside the error middlewares, so their 4xx/5xx responses carry them too. CORS answers a preflight outside those layers, so it carries no request id and none of the application's security headers, only the nginx ones.
- Unexpected errors and every `InfrastructureException` return `"Unexpected error"` — no stack traces, no internal details. The log line and the Sentry event carry the message and the traceback.
- Request timing logs only method, path, time to the first byte and status code — no request/response bodies. It wraps the error middlewares, so their answers have a line too. The path is percent-encoded, so it cannot start a log line of its own.
- WebSocket scopes pass the same middlewares. A handshake that fails is answered like a request (500, or 503 for a database outage) with the security headers and the request id; an accepted one carries the id in its 101 answer and in every log line of the session. After the accept an error goes on to the server, which closes the socket. A handshake refused with `websocket.close()` is the server's own bare 403. CORS does not apply to WebSocket: a route that authenticates by cookie checks `Origin` itself. `websockets` is only a development requirement: a project that uses WebSocket adds it to `infra/requirements/base.in` (nginx already forwards the `Upgrade` headers).
- Server errors are reported to Sentry once each. `init_sentry()` runs before the application is built and passes `failed_request_status_codes=set()`, so a status code alone is never an event (a probe's 503) and an `InfrastructureException` is not filed twice. The aiohttp integration is off: its breadcrumbs hold full URLs, tokens included. `trace_propagation_targets=[]` keeps trace headers off requests made through any other client. Log records never go to Sentry Logs (`LoggingIntegration(level=None)`): that feature sends each record with its arguments and `extra` past `before_send`, so none of the scrubbing above would apply.

**Why it matters:** Error messages are an information disclosure vector. Generic responses prevent attackers from inferring database schema, business logic, or technology stack from error output.

## Request ID Propagation

`src/core/request_context.py`, `src/core/middleware.py`, `loggers/__init__.py`

- An inbound `X-Request-ID` is only echoed back when it matches `^[A-Za-z0-9-]{1,64}$`; anything else (empty, overlong, containing CR/LF or other characters) is replaced with a freshly generated id, so a client cannot inject arbitrary content into log lines or the response header via this header.
- `CORS_EXPOSE_HEADERS` names `X-Request-ID`, so a front end on another origin can show the id of a request that failed.
- Behind Nginx the id is always the one Nginx generated (`proxy_set_header X-Request-ID $request_id;` in `infra/nginx/proxy.inc`), which already satisfies the pattern; the application-level validation is the fallback for direct access (dev, tests).
- The id is held in a `ContextVar` for the lifetime of the request, its stream and background tasks included, stamped onto every log record by `RequestIDFilter` and sent to Sentry as the `request_id` tag (the task id in a worker). An error that escapes the application keeps it for the server's own log line. So correlating one request's log lines never depends on trusting message text.

**Why it matters:** A client-controlled header echoed unvalidated into logs or headers is a log/response injection vector (CRLF, control characters, oversized values). Validating it at the boundary keeps request correlation useful without opening that door.

## OTP Generation

`src/core/utils/security.py`

- Uses `secrets.choice()` (cryptographically secure PRNG), not `random`.
- Numeric-only, configurable length.
- Stored in Redis as one-time tokens with TTL.
- Validated and invalidated atomically — cannot be reused.

**Why it matters:** `random` is predictable with enough samples. `secrets` uses the OS entropy source, making OTP values unpredictable even to an attacker who observes previous codes.

## Soft Delete

`src/core/database/mixins.py`, `src/core/database/repositories.py`

- `SoftDeleteMixin` adds `deleted_at` and `is_deleted` fields.
- `SoftDeleteRepository` automatically filters `is_deleted=False` on all queries.
- Deleted records are retained for audit trail and potential recovery.

**Why it matters:** Hard deletes destroy forensic evidence. Soft delete preserves an audit trail for incident investigation while keeping deleted data invisible to normal application queries.

## Backup Secrets

`.env.backup`, `docs/readme/backups.md`

- The bucket keys and the encryption passphrase live in `.env.backup`, which compose loads into the postgres and backup containers only. The app, worker and scheduler never receive them, and `check_env.py` refuses quotes, `$` and `#` in the file so every reader parses a value the same way.
- Backups are encrypted (`aes-256-cbc`) before they leave the box. The passphrase is kept outside the server; without it the bucket is unreadable.
- The bucket uses Object Lock in COMPLIANCE mode with a 9-day default retention. While a version is locked nobody can delete or overwrite it, the account owner included, and a leaked key can only add delete markers, which hide versions without removing them. Once a version's retention ends the key can delete that version for good. Nine days is longer than the weekly full-backup interval, so the newest full backup and everything after it stay locked until the next full exists; older backups inside the 14-day retention are not protected that way. Lifecycle removes noncurrent versions 10 days after they become noncurrent, which is the window for undoing delete markers (`docs/readme/backups.md`, *A stolen bucket key*). This lock, not the secrecy of the key, protects the newest history.
- Residual risk: the app connects as `POSTGRES_USER`, a superuser, so an SQL injection could read the postgres process environment through `pg_read_file('/proc/self/environ')` and with it the bucket keys and the passphrase. The lock still protects the history, but the attacker could read every backup. Keep SQL injection out through the ORM-only rule above.
- Key scope: a Hetzner S3 key reaches every bucket of its project. In a project that holds only the backup bucket the backup key is isolated; in a shared one (next to the media bucket) the other keys, the app's media key among them, can read the backups and add delete markers. The lock and the encryption hold either way, so a shared project is a valid choice, made by the box's owner.

**Why it matters:** the backups are the last copy after an incident, which is when an attacker with write access to the bucket would delete them. The lock makes that impossible for a key, and keeping the keys out of the app containers limits who can read them.

## Docker Security

`infra/docker/Dockerfile`

- **Multi-stage build:** build dependencies are not present in the final image.
- **Slim base image:** `python:3.14-slim-trixie` minimizes attack surface.
- **Non-root execution:** `appuser` is created and used for the runtime process.
- **Bytecode only from the build:** every `.pyc` comes from the image build, and `PYTHONDONTWRITEBYTECODE=1` stops the runtime from writing any.

**Why it matters:** Running as root inside a container means a container escape yields root on the host. Non-root execution, minimal images, and multi-stage builds reduce both the probability and impact of container compromise.

## Host Port Exposure (Docker & UFW)

`infra/docker-compose.yml`, `infra/docker-compose.override.yml`

**Why UFW does not protect Docker-published ports:** the short port syntax
`ports: "host:container"` binds `0.0.0.0` (all interfaces), and Docker rewrites
the destination of such traffic to the container in the `nat` table's
`PREROUTING` chain. The packet is then forwarded through the `FORWARD` chain,
where Docker's own rules accept it, and never reaches the `INPUT` chain that UFW
filters. As a result, a `ufw deny <port>` rule has **no effect** on a
container-published port: it is reachable from the internet even when UFW
reports the port as blocked.

**What the template does:**
- The base (production) compose file publishes **only Nginx (`80` and `443`)** on
  a public address. The services talk to each other over the internal
  `app-network` bridge by service name (`postgres:5432`, `redis:6379`,
  `app:8001`).
- Postgres and Redis are also published on the host's `127.0.0.1`
  (`POSTGRES_HOST_PORT`, `REDIS_HOST_PORT`), so an operator reaches them through an SSH
  tunnel and host-side integration tests reach them locally. Loopback binds are
  not reachable from the network, so the iptables bypass does not apply. The dev
  overlay (`docker-compose.override.yml`, local-only) adds the app port on
  `127.0.0.1` the same way.

**The remaining public ports (Nginx, `80`/`443`):** these are the intended front
door and are published on `0.0.0.0` and `[::]` by design. Because of the bypass above, UFW
alone will not govern them. The `firewall` role in `infra/ansible` ships the
policy that does: UFW for host listeners, plus a `DOCKER-USER` chain for container
traffic (Docker evaluates `DOCKER-USER` before every rule of its own). The chain
names no external interface - iptables accepts an interface name that does not
exist, so a renamed NIC would silently void an interface-bound rule - and drops
everything forwarded to a container except the public ports and Docker's own
bridges. A public port is the host port the client asked for, so a container that
listens on 80 inside stays closed when it is published on 5050. Its systemd unit
fills the chain before Docker starts, so containers restarted at boot are never
reachable unfiltered, and re-applies it whenever Docker restarts.

The result: the SSH port, `80` and `443` reachable from the internet, everything
else through an SSH tunnel only. `firewall_public_tcp_ports` lists the public host
ports, `firewall_trusted_interfaces` admits a provider's private network. See
[`infra/ansible/README.md`](../../infra/ansible/README.md).

The same provisioning closes SSH to keys only, without root, for two accounts:
`ops` for people (sudo) and `deploy` for CD (no sudo, no pty, no forwarding). The
CD key is still a root key in effect, because `deploy` is in the `docker` group.

[`ufw-docker`](https://github.com/chaifeng/ufw-docker) solves the same problem by
wiring Docker traffic through UFW's `route` rules, if you would rather manage the
policy from UFW alone.

**Why it matters:** publishing Postgres/Redis on `0.0.0.0` exposes
unauthenticated-by-default data stores to the internet, silently bypassing the
host firewall. Keeping backing services on loopback and constraining the one
public port via `DOCKER-USER`/`ufw-docker` closes that gap.

## Nginx Hardening

`infra/nginx/app.conf`, `infra/nginx/access_log.conf`, `infra/nginx/main.conf`, `infra/nginx/proxy.inc`, `infra/nginx/error_pages.inc`, `infra/nginx/security_headers.inc`

- `server_tokens off` — no version disclosure, set once for the whole http context.
- Unknown hosts are dropped: a `default_server` answers every Host that is not a configured `server_name` with 444 (no response at all), and under TLS refuses the handshake for an unknown SNI name. A forged Host never reaches the app, and nothing nginx builds — the http-to-https redirect uses `$server_name` — reflects one. The app itself never redirects to its slash-twin path (`redirect_slashes=False`), the one place it used to build a URL from the Host header.
- Only GET, HEAD, POST, PUT, PATCH, DELETE and OPTIONS reach the app; TRACE and every other method answer a JSON 405 from nginx.
- The errors nginx answers itself (400, 405, 413, 414, 421, 429, 502, 504) carry the same JSON body as the app's, never nginx's HTML page.
- `/ready/` and `/health/` answer only loopback and private networks, the `app-network` gateways excepted (Docker forwards published-port connections it proxies from there); anyone else gets the app's JSON 404. `/live/` stays public.
- Flood limits per client, an IPv4 address or the /64 of an IPv6 one (`limit_req` and `limit_conn` in `main.conf` and `proxy.inc`): 100 requests a second with a burst of 400, and 200 requests in work at once. They sit above the application's limits per route and cover what those do not: routes without a limit. An office behind one address that opens twenty pages of twenty calls at once stays inside the burst. A request over a limit gets the application's 429 body with `retry_after`. `/live/` has its own budget, 10 a second with a burst of 20; `/ready/` and `/health/` have none, being closed to the public.
- A WebSocket or a streamed answer counts toward the 200 for as long as it lives: raise `limit_conn` in a project that keeps several open per user.
- **Behind a CDN or a load balancer, tell Nginx who the client is**, or all visitors count as one: set these in the API's `server` block, with the proxy's ranges. Nginx then passes the real address on, so `TRUST_PROXY_HOSTS` needs no change.

  ```nginx
  set_real_ip_from 203.0.113.0/24;
  real_ip_header X-Forwarded-For;
  real_ip_recursive on;
  ```

- `client_max_body_size 20m` — the upload limit, kept in sync with `S3_MAX_UPLOAD_SIZE_BYTES`. The lower cap for every other body is the application's ([Request Body Limits](#request-body-limits)): the template has no upload route nginx could name.
- The request log leaves out the query string and the Referer, where one-time tokens travel. The nginx error log prints both when it refuses a probe or cannot reach the application; that format is fixed.
- Proper proxy headers (`X-Real-IP`, `X-Forwarded-For`, `X-Forwarded-Proto`).
- WebSocket upgrade support with secure defaults.
- Security headers in `security_headers.inc`, which every server and every error location includes; `proxy.inc` hides the application's copies of the same headers (`proxy_hide_header`), so a proxied response carries each once. nginx drops the enclosing level's `add_header` directives in any location that declares its own, and the JSON error pages add CORS headers, so a server-level copy alone never reached them.
- `proxy.inc` holds the proxy body shared by the plain-http server and the TLS
  server in `tls.conf.example`, so the two cannot drift apart.
- `Strict-Transport-Security` is sent by the application only, never by Nginx. Two
  HSTS headers with different `max-age` or `preload` values contradict each other,
  and a browser resolves that by taking whichever arrived first — leaving how long
  clients are pinned to HTTPS up to header ordering.

**Why it matters:** Nginx is the outermost layer. Version disclosure aids targeted exploits. Size limits prevent memory exhaustion. Correct proxy headers ensure the application sees real client information for rate limiting and logging.

## Cache Architecture

`src/core/cache/`

Every cached value is serialized as JSON and decoded through a `TypeAdapter` built
from the caller's declared type (`src/core/cache/serializer.py`) — there is no
pickle path anywhere in this layer. A compromised or untrusted Redis instance can
hand back malformed JSON, which fails to decode, but it cannot make the process
execute arbitrary code the way a pickle payload could.

The declared type is the return annotation of an `@cached` function or a
`@cached_route` endpoint, where it must equal the route's `response_model`. A payload
it does not accept, such as one stored by the previous release, is a miss, and the
value computed next replaces it. A type whose dump is not its value - one with a
`SecretStr`, a `SecretBytes`, a `Secret[...]` or a field declared with `exclude` - is
refused when the decorator runs, at import. Two more cases are not detected there:
- A `field_serializer` runs twice, on the dump and on the response built from it. One
  that is not idempotent (`cents * 100`) changes the body; compute such a value in
  the endpoint instead.
- An infinite or NaN `float` is dumped as `null`, which a `float` field rejects, so
  the route answers 500. JSON has no such number: declare the field `float | None`,
  which is what a client receives without the cache too.

Invalidation deletes a version counter over Lua, not a key scan or a tag registry —
there is no `KEYS`/`SCAN` call and no set of members to enumerate. An entry answers
to its namespace (`cache.invalidate(namespace)`) and to every tag its key declares
(`cache.invalidate_tags("users")`); each is one counter, so a tag flush costs one
key deletion no matter how many entries carry the tag. A read that finds a counter
missing is a miss. Before the value is computed the miss reserves the generation of
every counter, starting the missing ones from the Redis server clock, so a deleted
or evicted counter never readdresses a stored value. The write stores the value only
while every counter still holds its reserved generation, so a value computed across
an invalidation is returned to its caller and never stored. A miss therefore costs
three round trips: read, reserve, write. When the reservation fails, the value is
computed and not stored; nor is a value that took longer than
`RESERVATION_TTL_SECONDS` (five minutes) to compute, once the counters its
reservation started have expired. `get_or_set`, `@cached` and `@cached_route` do
this; other code calls `read_or_reserve` first and `set_reserved` after computing.

**Fail-open, and what it costs:** a read, a reservation or a write swallows an
outage, so a Redis failure degrades the API instead of breaking it. An outage is a
lost connection, a timeout, a full connection pool, or a Redis that refuses writes:
out of memory (`OOM`), unable to persist (`MISCONF`), demoted to a replica
(`READONLY`) or short of replicas (`NOREPLICAS`). Each of these calls has half a second
(`CALL_DEADLINE_SECONDS`), the wait for a connection included, and a read that
failed is not followed by a reservation, so a hung Redis costs a request one
deadline. A Redis that only refuses writes keeps serving hits, with one exception:
under `MISCONF` it refuses `PING` as well, so a read on a connection due for its
health check (idle for 30 seconds) is a miss.

`invalidate`, `invalidate_tags` and `delete` swallow only an unreachable Redis.
While Redis answers, the value they failed to retire is still being served, so they
report the refusal to Sentry and raise a 503. Deletions have the client's own
timeouts instead of the deadline. `OOM` never refuses one.

A flow invalidates before its commit and before it ends a session or spends a link,
so a refusal leaves both the row and Redis as they were, and a mailed link stays
usable. The flow invalidates once more after the commit, for what a reader stored in
between. A refusal then cannot undo the commit: the after-commit runner swallows it,
and the stored value keeps serving until its TTL runs out.

The outage is reported once per cooldown. The recovery is reported only at a stored
value, since a Redis that refuses writes still answers reads, and only after a
minute without a failure, so a Redis at the edge of `maxmemory` that refuses a write
more often than once a minute stays one incident. Everything else Redis can raise (a
malformed command, a broken script) propagates, because that is a bug and hiding
it would also burn the degradation reporter's cooldown and mute the report of a
genuine outage.

The price of failing open is on the write path: an invalidation that finds Redis
unreachable is swallowed, the transaction still commits, and a value cached before
the outage keeps serving until its TTL runs out. Route TTLs are the bound on that
staleness; a project that needs a hard guarantee routes invalidation through the
outbox instead.

**Key hygiene:** a cache key's `suffix` (`CacheKey(namespace, suffix, tags)`) must
never carry an email address, phone number, token, or other identifying value that
isn't already the endpoint's own path parameter. The same rule binds tag names,
which are shared across namespaces and so must describe a kind of entry
(`users`, `catalog`), never one subject. Key builders live per domain
(`src/user/cache_keys.py` is the reference) precisely so this rule has one place to
enforce, instead of every call site assembling its own key string.

**`CacheScope.PRIVATE` vs `CacheScope.PUBLIC`:** `@cached_route` requires an explicit
`scope`, and the two are not interchangeable safety-wise.
- `PRIVATE` requires an `identity` callback and emits `Cache-Control: private, no-cache`. Use
  it whenever the response body differs by caller — the response for user A must
  never satisfy a request from user B's browser or a shared proxy sitting between
  them. If the identity callback returns `None` for a given request (caller cannot
  be identified), the decorator bypasses the cache entirely for that call rather
  than risk collapsing distinct callers onto one entry. The identity is appended to
  the cache key by the decorator itself, not by the key builder — a builder is free
  to ignore who is asking, and a `PRIVATE` entry is still per-caller.
- `PUBLIC` emits `Cache-Control: public, no-cache`. Under RFC 9111 §3.5, a
  shared cache (a CDN, a corporate proxy, any intermediary between the client and
  this API) is normally forbidden from storing a response to a request that carried
  an `Authorization` header — unless the response explicitly says `public`. Setting
  `PUBLIC` on an authenticated endpoint is exactly that override: it tells every
  intermediary on the path that it is allowed to cache and replay this
  authorization-gated response to other clients. Two headers narrow that. `no-cache`
  makes a cache ask the API before each reuse, so the permission check runs again;
  `client_max_age` gives that up for as long as it says. `Vary: Authorization`, which
  `PRIVATE` responses carry too because a browser outlives a sign-in, keys the stored
  entry by the credential that produced it.

  `Vary` narrows the blast radius; it does not make `PUBLIC` safe by itself. It
  says nothing about callers who share one token, and it does not apply to this
  API's own Redis entry, which is shared by every permitted viewer by design.

  `GET /v1/users/{user_id}` (`src/user/routers.py`) does this deliberately: it
  is open to the user themself or to any caller holding the `VIEW_USERS`
  permission (`require_self_or_permission`), but the response body is identical
  for every caller allowed to see it — there is nothing in it that varies by
  who is asking, so one shared cache entry per `user_id` is the intended behavior,
  not a leak. The template ships no CDN or shared caching proxy in front of the
  API, so today `PUBLIC` only affects `RedisCache`, which nothing outside this
  process can reach. **If a project adds a CDN or a shared caching proxy in front
  of the API, any endpoint using `PUBLIC` must be re-evaluated first** — a response
  that looks caller-independent today can stop being so after a future change to
  the endpoint (e.g. adding a per-viewer field), and at that point `PUBLIC` would
  let the shared cache serve one caller's data to another. When the response does
  vary by caller, or when in doubt, use `PRIVATE` with an `identity` callback
  instead.

**Why it matters:** JSON-only serialization removes a remote-code-execution vector
that pickle-based caches carry. Version counters remove an entire class of
invalidation bugs — a partial purge, a tag set that drifted out of sync with the
entries it was supposed to name — because nothing is enumerated: an entry that
resolves a deleted counter is no longer addressable. The `PUBLIC`/`PRIVATE`
distinction is what stands between "one cache
entry serves every permitted viewer" and "one user's cached response leaks to
another" once a shared cache sits on the request path.

## Taskiq Task Security

`src/user/auth/tasks.py`, `taskiq_worker/app.py`

- Tasks receive only email addresses, not full user objects or tokens — tokens are created inside the task.
- The worker's Redis client (`get_tasks_redis_client`) is one per worker process, shared across task runs and closed at worker shutdown (`close_tasks_redis_client`).
- A failed run takes back only what it holds: it retires its own challenge and releases the throttle slot it owns, which also takes its mail out of the daily count, then re-raises. That covers a challenge whose store failed, since Redis may have applied it and lost the reply. A newer send to the same address keeps its slot and its link.
- A retry that finds a challenge live sends nothing: a newer send reached the same mailbox. If the failed run could not retire its own challenge (Redis unreachable), the retry stops at that one too and the user asks for a new link. The retry cannot tell the two apart, so a skip is logged as a warning.
- A retry re-reads the account first and sends nothing once the mail has no use: the account is blocked or deleted, the address is already verified (verification mail), or the password was reset or changed after the request (reset mail). The last one is read from the event log against the `requested_at` argument of the task.
- Registration claims the same per-address slot as a resend. A busy address skips the email and the registration still succeeds.
- `RetryMiddleware` (`taskiq_worker/middlewares.py`) retries tasks opted in via `retry_on_error=True`. By default a task runs at most 3 times, about 60 s apart. A `max_retry_delay` label doubles the delay before each retry up to that many seconds: the email tasks (`DELIVERY_RETRY_LABELS`, `src/core/email_service/tasks.py`) run up to 8 times over about 90 minutes, the longest delay 30 minutes. Each retry is written as JSON to a Redis schedule source (`ListRedisScheduleSource`, `taskiq_worker/broker.py`; its default serializer is pickle, which would run the code of anyone able to write to Redis) and fired by the scheduler process. A `NotRetryableError` ends a task at once: a mail whose every recipient the SMTP server refused as a wrong address (a 5xx code with enhanced status `5.1.x`, except `5.1.7` and `5.1.8`, which refuse the sender) is reported once, by its codes. Any other refusal, a quota or a blocklist included, is retried. An attachment that is missing from S3 or over the size limit ends the task the same way, except a missing one under `S3_TREAT_ACCESS_DENIED_AS_MISSING=true`, which may be a permission to fix. Delayed retries need the scheduler running, and idempotence-free tasks stay out.
- Redis Streams delivery is at-least-once: a worker XACKs a message only after the task finishes, so a worker crash between sending the email and acking can redeliver the task and duplicate the send — an accepted trade-off, not a defect.
- `infra/redis.conf` enables AOF (`appendfsync everysec`) alongside the RDB snapshots, since this Redis now also holds the task stream: an RDB-only setup can lose queued jobs written since the last snapshot on a crash.
- `taskiq_worker/broker.py`'s `STREAM_MAXLEN` bounds stream growth (acked entries are never otherwise removed), sized well above any realistic backlog for this workload — `XADD MAXLEN` trims oldest-first regardless of ack state, so a cap sized too close to real traffic could discard unacknowledged work.
- PII lifecycle: task payloads (email addresses, etc.) persist in the Redis stream until `STREAM_MAXLEN` trims them and live on disk in the AOF/RDB volume until then. Outbox rows keep the same task args in Postgres for 7 days after publishing, and for 30 days once they are `FAILED` (`outbox_purge`, `src/core/outbox/tasks.py`). Worker-side dedup keys (`taskiq:done:{task_id}`, 1-hour TTL, and the running claim `taskiq:running:{task_id}`, held while the task runs) and the delivery counter of an unknown task (`taskiq:unknown:{task_id}`, 1-day TTL) carry no payload.
- `send_email_with_s3_attachments_task` (`src/core/email_service/tasks.py`) carries S3 object keys, never file bytes or local paths — the attachment content itself never touches the Redis stream or the outbox row, only the key string does. The task deletes the objects only after a confirmed send and only when called with `cleanup=True`, so a retry can re-download and re-send the same keys; a task picked up after S3 was disabled fails with `InfrastructureException` instead of silently dropping the attachment. Upload the objects before queueing the mail: the task does not wait for a missing one (see the retry rules above).

**Why it matters:** taskiq serializes task arguments onto the Redis stream. Passing tokens or sensitive objects through it expands the attack surface. Creating tokens inside the task keeps sensitive material within the application boundary.
