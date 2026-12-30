# Adding an Auth Realm

An auth realm is everything that distinguishes one class of principal (users,
staff, a partner API) from another: its signing secrets, its token lifetimes, its
Redis key namespace, and its cookie names. `src/core/auth/` implements token issuing,
verification, rotation, cookies, CSRF, single-use challenges and the request
dependencies once, parametrized by an `AuthRealm` (`src/core/auth/realm.py`).
Everything under `src/user/auth/` is the *user* realm's declaration and
wiring - a template for a second realm, not code the second realm calls into.

## Part 1: Declaring a New Realm

Follow `src/user/auth/` as the worked example throughout.

1. **Declare the realm.** Create `src/<module>/auth/realm.py`:
   ```python
   STAFF_AUTH_REALM = AuthRealm(
       name="staff",
       session_secret=lambda: config.jwt.JWT_STAFF_SECRET_KEY,
       access_ttl_minutes=lambda: config.jwt.STAFF_ACCESS_TOKEN_EXPIRE_MINUTES,
       refresh_ttl_minutes=lambda: config.jwt.STAFF_REFRESH_TOKEN_EXPIRE_MINUTES,
       reuse_grace_seconds=lambda: config.jwt.REFRESH_TOKEN_REUSE_GRACE_SECONDS,
       one_time_secrets={...},  # only the purposes this realm actually issues
       refresh_cookie_path="/v1/staff/auth/login/refresh",
   )
   ```
   The lifetimes are the realm's own: a staff session can be shorter than a user's.
   A realm that wants the users' values names their settings. Declaring an access
   lifetime longer than the refresh lifetime fails at startup, since a session wipe
   could not find such a token. `reuse_grace_seconds=lambda: 0` turns every replay of
   a rotated-out refresh token into a reuse; the price of a longer window is in
   [security.md](security.md#refresh-token-rotation-and-reuse-detection).

   The name becomes the Redis key prefix and the default cookie names
   (`<name>_refresh_token`, `<name>_csrf_token`). `refresh_cookie_path` must
   match where the realm's router ends up mounted (step 6) - a test should
   pin this the way `tests/unit/src/user/auth/test_token_transport.py` pins
   the user realm's.

2. **Add the secret to config.** One field per realm in `JWTConfig`
   (`src/main/config.py`), e.g. `JWT_STAFF_SECRET_KEY: str = Field(min_length=SECRET_MIN_LENGTH)`,
   plus one entry per single-use purpose the realm declares and one per lifetime of
   its own (`Field(gt=0)`). Add the same
   variables to `.env.example` (with the `-not-real` placeholder marker) and
   `.env.test`. Nothing else in config changes: `JWTConfig.reject_shared_secrets`
   already walks every `*_SECRET_KEY` field by name, so a new field is
   automatically checked for collisions against every other realm's secrets -
   no update needed there. That validator compares config *field values*, not
   realm *declarations*: it cannot catch step 1's `session_secret` lambda
   copy-pasted to read `JWT_USER_SECRET_KEY` instead of the new field - that
   passes the validator cleanly (both fields hold different values, and
   nothing checks which realm reads which). Double-check the lambda names
   the realm's own field before moving on.

3. **Create the principal.** A model (`src/<module>/models.py`), a repository
   (`src/<module>/repositories.py`, declarative one-liner over `BaseRepository`),
   and a `policies.py` with the admission gate - the callable `build_realm_auth`
   will call to decide whether an authenticated principal may actually use the
   session (`src/user/policies.py`'s `ensure_can_use_session` is the reference:
   raise the real, unmasked reason, since the caller already holds a valid token).
   The principal reaches the gate and the endpoint detached from the session,
   with its columns loaded and no relationship beyond what its mapper loads
   eagerly: the gate reads columns only, and a write re-reads the row inside
   its own unit of work.

4. **Wire the realm's dependencies.** `src/<module>/auth/dependencies.py`:
   ```python
   MODULE_AUTH = build_realm_auth(
       realm=STAFF_AUTH_REALM,
       principal_type=Staff,
       repository_factory=StaffRepository,
       admission=ensure_staff_can_use_session,
   )
   AuthenticatedStaff = Authenticated[Staff]
   get_token_cookie_responder = MODULE_AUTH.cookie_responder
   get_current_staff = MODULE_AUTH.current_principal
   # ... one alias per RealmAuth field the module's router needs, following
   # src/user/auth/dependencies.py's list verbatim.
   ```
   `on_refresh_reuse` is optional: an async callback given the
   `RefreshTokenReuseError` (subject and session id) and the caller's address
   once a reused refresh token has ended its session. A realm that records
   nothing leaves it out; one that records passes the same function here and to
   `RefreshAccessUseCase`, since either may detect the reuse. It opens its own
   database session (`src/user/auth/refresh_reuse.py`).
   This file stays short, like the user realm's, whose only addition to the
   aliases is its `get_user_actor` helper.

5. **Write the router.** Login and any realm-specific flows (register, email
   verification, password reset, ...) are the module's own scenarios - build
   them the same way `src/user/auth/usecases/login.py` does, using
   `issue_session_pair` and `LoginThrottle` from
   `src/core/auth/session_issuance.py`: `take` a slot before hashing, `give_back`
   on every failure that refused no password, `clear` on success. A flow that
   mails a link claims `claim_send_slot` (`src/core/auth/send_throttle.py`)
   for its address, under `realm.keys.link_sends`. Spending the link
   deletes that key in the same Redis operation: `decode_one_time_token` does it
   itself, `ActiveChallengeRegistry.consume` takes the key as `also_delete`. A
   flow that ends the link unspent (a password change, a deleted
   account) calls `retire_mailed_link`. A link that confirms an address a stranger
   could have registered is spent together with the account's password:
   `read_one_time_token` checks the link, and `ActiveChallengeRegistry.consume`
   spends it once the password matched. A flow that can still be refused after
   reading the link, as the password reset is by a cache invalidation, spends it
   the same way, under the row lock. Refresh and logout need no new
   UseCase at all: import `RefreshAccessUseCase` and `LogoutUseCase` from
   `src/core/auth/usecases/` and give each a thin provider module next to the
   realm's other usecases - `src/<module>/auth/usecases/refresh_access.py`
   and `src/<module>/auth/usecases/logout.py`, mirroring
   `src/user/auth/usecases/refresh_access.py` / `logout.py`. The refresh route takes
   its transport from the realm's `refresh_transport`, never from
   `get_token_transport`: a refresh by cookie must not answer in the body. It
   declares `verify_csrf` before the limiter keyed by
   `session_id_from_refresh_token`, which reads the cookie.
   `get_refresh_access_use_case` takes
   `redis_client: Annotated[Redis, Depends(get_redis_client)]` and builds
   `RefreshAccessUseCase` with the realm and an admission callable, plus
   `on_refresh_reuse` where the realm has one; the router passes the caller's
   address to `execute` as `ip`. The logout
   provider builds `LogoutUseCase(redis_client, realm=...)`, which takes no
   admission; the user realm wraps it in `UserLogoutUseCase` only to record a
   sign-out event through the unit of work, so its provider also depends on
   `get_unit_of_work`. The router only imports the provider and depends on it,
   the same way it depends on every other UseCase. Copying the core UseCase
   into the realm is exactly what this factoring was meant to avoid.

6. **Mount the router.** Add it to `src/main/presentation.py` under `/v1`,
   then check that the mounted path matches the `refresh_cookie_path`
   declared in step 1 - a mismatch breaks browser refresh silently, because
   the refresh cookie is scoped to a path the router was never served at.

7. **Copy `permissions/`.** Duplicate `src/user/auth/permissions/` into the
   new module, replace `Permission`/the role enum and `ROLE_PERMISSIONS` with
   the new realm's, and repoint `checker.py`'s `get_current_user` import at
   the new realm's `get_current_<principal>` alias from step 4.

**`src/core/auth/` is not touched by any of this.** If adding a realm seems
to require a change there, the abstraction has leaked somewhere upstream of
this recipe - treat that as a separate change to propose and review on its
own, not a shortcut to fold into the new realm's commit.

## Part 2: An OTP Delivery Channel

A realm that authenticates by one-time code (SMS, email) instead of a
password reuses the same core, plus `ActiveChallengeRegistry`
(`src/core/auth/challenges.py`):

- **Never store the code itself.** `ActiveChallengeRegistry.consume`
  (`src/core/auth/challenges.py`) checks the presented value against the
  stored one with a plain equality comparison, so the stored value must be
  deterministic - Argon2 (`src/core/utils/security.py`'s password hasher) is
  salted and produces a different hash every call, which would make every
  check fail. Use a keyed digest instead: `hmac.new(realm.one_time_secret(purpose).encode(), code.encode(), hashlib.sha256).hexdigest()`,
  computed the same way to store and to compare. Keying the digest with the
  realm's own one-time secret means a Redis dump still doesn't hand a reader
  a table to brute-force the code against.
- **A correct code is spent by the check itself.** `consume` compares and
  deletes in one Redis operation, so exactly one of any number of concurrent
  presentations of one code gets through, and a successful check needs no
  follow-up `invalidate` - calling one retires whatever challenge is live by
  then, which may already be a newer one. The other side of that contract: a
  caller whose own work fails after a successful `consume` must issue a new
  code rather than expect the old one to work again.
- **Count attempts separately from the challenge.** A wrong value deliberately
  consumes nothing - the code stays live for its owner - so this class alone
  gives a short numeric code no brute-force resistance, and the counter is
  mandatory rather than optional for one. The challenge key holds the live
  code's digest; a second, realm-keyed counter tracks failed attempts against
  it, independent of the challenge's own TTL. Exhausting the counter should
  retire the challenge (`ActiveChallengeRegistry.invalidate`) rather than
  leaving it guessable until it expires on its own.
- **TTLs are minutes, not seconds** - an OTP a user has to fetch from a text
  message or an inbox needs more slack than an in-process token exchange.
- **Sending is a side effect, so it lives in a UseCase**, calling the SMS or
  email adapter directly - never from a Service. Generating the code, hashing
  it and calling `ActiveChallengeRegistry.store` all happen in the same
  UseCase, before the send, so a failed send never leaves a stored challenge
  the user was never told the value of.
