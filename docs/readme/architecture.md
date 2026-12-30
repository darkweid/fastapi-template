# Architecture and Structure

## Core Architectural Patterns

### Unit of Work (UoW) Pattern
The `src/core/database/uow/` package keeps DB work transactional and coordinates repositories.

- Transaction management: groups multiple DB operations to succeed or fail together.
- Repository coordination: single transaction boundary for multiple repositories.
- Clean API design: consistent interface (`commit`, `rollback`) for callers.
- Exit contract: leaving the UoW context without an explicit `commit()` rolls the transaction back - commit is never implicit. After `commit()` or `rollback()` any later use of the unit, its `session`, repositories and `publish` included, raises `RuntimeError`.
- Request session: the auth dependency loads the principal, detaches it and ends its own read transaction (`load_principal` in `src/core/auth/dependencies.py`), so an authenticated request holds no connection while its handler waits on something outside the database. A UoW is always the top-level transaction: entering one on a session that an earlier read (or an enclosing UoW) has already put in a transaction raises `RuntimeError`, so such a read goes through `detached_read` or moves inside the UoW.
- Reads after authentication: a dependency that reads the database once the principal is loaded (the object a path names, a membership, a role) wraps the read in `detached_read` (`src/core/database/detached.py`), the helper `load_principal` itself goes through. What it passes to `read.detach(...)` leaves the session together with everything already eager-loaded under it (`expunge` does not cascade along relationships), and the block rolls back the transaction when it opened it, also when it raises. Without it the read begins a transaction that lives until the response. The same applies to a use case that reads on `uow.session` before a slow step outside its UoW block. What such a dependency returns is a detached snapshot: read it, never mutate it, `refresh` it or attach it to a relationship; a write re-reads the row inside its UoW.

Implementations:
- `SQLAlchemyUnitOfWork`: AsyncSession-based implementation and the contract itself (`uow/sqlalchemy.py`).
- `ApplicationUnitOfWork`: app-specific factory wiring repositories (`uow/application.py`).

### Main Module Architecture
`src/main/` wires the app and isolates bootstrapping concerns.
- `config.py`: Pydantic settings for DB, Redis, JWT, etc. `.env` is used by default; `.env.test` is used when `TESTING=true`.
- `docs.py`: interactive API docs: open under DEBUG, behind HTTP Basic when `DOCS_USERNAME` and `DOCS_PASSWORD` are both set, not published at all otherwise.
- `event_subscribers.py`: `EVENT_SUBSCRIBERS`, registered by both entry points at import.
- `lifespan.py`: startup/shutdown lifecycle (init/cleanup external resources).
- `openapi.py`: Swagger UI parameters.
- `presentation.py`: API assembly, versioning, exception handlers.
- `route_logging.py`: logs routes grouped by method/tag for debugging.
- `sentry.py`: Sentry init; `SENTRY_ENABLED` gates it even if the DSN is set, and it is skipped in DEBUG/TESTING. Called before the application is built. A process whose requests carry secrets passes `disabled_integrations`, `before_send` and `before_send_span` to keep them out of every event. Frame locals, request bodies, query values, cookies, the client IP and proxy headers stay out through `data_collection`, and `LoggingIntegration(level=None)` keeps log records out of Sentry Logs: logs ship from the container's output, INFO and up are breadcrumbs, and only CRITICAL records become events.
- `web.py`: initializes Sentry, then the FastAPI app factory with middleware, CORS, routers.

Benefits:
- Separation of concerns per file.
- Modularity and extendability.
- Centralized configuration and consistent error handling.
- Clear startup/shutdown ownership for resources.

### Core Components (extended)
- **Storage (S3):** Async adapter in `src/core/storage/s3` with presigned URLs, UploadFile support, and paginated listings. Use via DI (`src/core/storage/s3/dependencies.get_s3_adapter`). A route that takes a file is listed in `UPLOAD_PATHS` (`src/main/presentation.py`), or its files stop at the 1 MiB cap of every other body; see [Request Body Limits](security.md#request-body-limits).
- **Email attachments:** `EmailService.send_file_to_email_with_delay` queues a mail with a list of S3 object keys, since the worker may not share a filesystem with the caller and file bytes would bloat the Redis stream. Upload the files first, then pass their keys (`S3_ENABLED=true`; with S3 off, both the call and a task already queued fail with `InfrastructureException`): the task attaches each object under its basename and does not wait for a missing one. With `cleanup=True` it deletes the objects after a confirmed send only, so a retry can send the same keys. `send_email_with_attachments` sends at once from local `Path`s and deletes them only with `cleanup=True`.
- **Outgoing HTTP:** `src/core/http` - the client every third-party integration builds on; see [http-client.md](http-client.md).

### The Two Paths of a Request

A request takes one of two paths. Which one depends on whether it changes anything.

| | Read | Write |
|---|---|---|
| Path | route → service → repository | route → use case → unit of work → repositories |
| Example | `GET /v1/notes/{note_id}` → `NoteService.get_visible` | `PATCH /v1/notes/{note_id}` → `UpdateNoteUseCase` |
| Session | given to the service by its provider (`get_note_service`) | `uow.session`, passed to every repository call |
| Transaction | nothing to commit; it ends with the session | one, ended by an explicit `commit()` |
| Access to the object | the service method checks it before it returns the row | the use case checks it on the row it has locked |
| Event log | nothing recorded | `uow.publish(...)` before the commit |

**A read** needs no use case: one that only called a service method would be a proxy. `BaseService` gives a module `get_single`, `get_single_or_404`, `get_list` and `get_paginated_list`; a module adds a method of its own when the read carries a rule, as `NoteService.get_visible` does. The route turns the row into its response model.

**A write** is always a use case. `UpdateNoteUseCase` shows the order of the steps:

1. Open the unit of work.
2. Read the row with `for_update=True`, so everything after it decides on current values.
3. Check that the caller may change this object.
4. Update through the repository, then `flush()`.
5. Record the event with `uow.publish(...)`.
6. `commit()`. Nothing on the unit of work may be called after it.

Calls that leave the process (S3, email, HTTP) and password hashing stay outside the transaction. A mail is queued through the outbox in the same transaction as the change it reports.

A use case is also the right place for a scenario that changes no row but has several steps or an external system, such as `RefreshAccessUseCase`, which rotates the tokens in Redis.

**Where a rule lives.** A rule two entry points share is a pure function in the module's `policies.py`, called by the service on the read path and by the use case on the write path. A service knows its own repository and no external system. A service method that grows past 30-40 lines, or takes three steps, has become a scenario: move it to a use case.

**Import directions.** `src/core` imports no domain module, and a domain module reaches another one only through the modules that one offers. `tests/unit/test_import_direction.py` holds the list and the exceptions.

### Routers Never Receive a DB Session
Routers only inject the Service or UseCase they call; the session itself stops one layer earlier. No exceptions — the system probes get theirs the same way, through `get_readiness_service`, not through a session dependency on the route.
- `BaseService.__init__(repository, session, response_schema=None)` takes the session as a constructor argument; the DI provider that builds the service (e.g. `get_user_service`, `get_readiness_service`) resolves it via `Depends(get_session)` and passes it in. Every method then forwards `self.session` to the repository — none accepts a `session` argument.
- `BaseService` only reads. A write goes through a use case and its unit of work, where the lock, the ownership check and the event log are.
- Anti-pattern: injecting `AsyncSession` into a router, or passing a session from a router into a service method.

### Repository Access
- All DB work goes through repositories; no direct SQL in usecases/services/routers.
- Prefer base repository methods (e.g., `get_single`) before adding custom queries; if the same filters/settings are reused 2–3 times or more, extract them into a custom repository method.
- `get_list` and `get_paginated_list` take `where=[...]` for a condition the keyword filters cannot express, such as `Project.id.in_(select(Member.project_id).where(...))` for "projects I am a member of". The server builds these clauses, never client input.
- A read with `for_update=True` locks `FOR NO KEY UPDATE`, returns the values the lock returned rather than the ones the session already held, and locks a list by ascending primary key. Decide on what it returned, inside the UoW.
- Keep repositories focused on data access; put orchestration and business logic in usecases/services.

### List Queries (Search, Sort, Date Range)
A list endpoint's search, sort and date-range filtering is described declaratively with `ListQuery` (`src/core/database/query.py`), not hand-rolled per repository.

- **Repository side:** a repository opts client-selectable sorting in by declaring `searchable_fields`, `sortable_fields` and `default_order_by` as class attributes on `BaseRepository`. Both allowlists are empty by default — a client cannot search or pick a sort column until a domain explicitly opts it in, because `search` and `order_by` arrive from client input and must never reach an arbitrary column. Never put secrets, hashes or tokens in `searchable_fields`. This does not mean an undeclared repository has no ordering at all: when the client omits `order_by`, results are ordered by `default_order_by` if set, else by `created_at` if the model has that column, else only by the primary key.

```python
class ArticleRepository(SoftDeleteRepository[Article]):
    model = Article
    searchable_fields = ("title", "summary")
    sortable_fields = ("created_at", "title")
    default_order_by = "created_at"
```

- **Word-by-word search:** the search is split on whitespace, and every word (at most `MAX_SEARCH_WORDS` distinct ones, letter case ignored, `ё` read as `е` on both sides through `searchable_text`) must be a substring of some searchable column, in any order: `Ada Lovelace` finds the row whose `first_name` holds one word and `last_name` the other. Text a row shows from a parent table is opted in by overriding `_related_search` with a `RelatedSearch(target, onclause, columns)`; `get_paginated_list` adds that `LEFT OUTER JOIN` to the page and its count only while a search is active, so a plain page read pays nothing. The join must reach at most one row per model row, or the page and its count multiply. A repository paging by hand passes its page and count statements through `_apply_list_filters`, which reads the hook once: two reads would build two aliases of an `aliased()` target and cross join them. `ILIKE '%word%'` uses no btree index; a table that grows with its users wants a `pg_trgm` GIN index over `searchable_text(column)` of its searchable columns - the same expression, or the planner cannot match it.
- **Construction-time validation:** `BaseRepository.__init__` runs `_assert_list_query_fields()`, which checks that every declared `sortable_fields` / `default_order_by` attribute resolves to a real column (not a hybrid property or a relationship — neither is orderable, and both would otherwise pass and crash at query time instead) and that `searchable_fields` are text columns (`String`, not `Enum`). A misdeclared column raises when the repository is constructed, not when a request supplies a bad field — a developer-time error, not a client-triggered one.
- **HTTP side:** endpoints declare `Annotated[ListQueryParams, Query()]` (`src/core/pagination/schemas.py`) and translate it with `params.to_list_query(date_field=..., conditions=...)` into a `ListQuery`. Both `date_field` and `conditions` are chosen by the server — the client only supplies `search`, `order_by`, `order`, `date_from`, `date_to`. `ListQueryParams` inherits `extra="forbid"`, so an unlisted query parameter (an analytics tag, a cache-buster, an ad-hoc filter) is rejected with 422 rather than silently ignored; a route that needs extra filters subclasses `ListQueryParams` (or `SortableListQueryParams` when its repository declares no `searchable_fields`, so `search` is not published) instead of declaring them alongside it.

```python
@router.get("/articles")
async def list_articles(
    params: Annotated[ListQueryParams, Query()],
    use_case: Annotated[ListArticlesUseCase, Depends(get_list_articles_use_case)],
) -> PaginatedResponse[ArticleViewModel]:
    return await use_case.execute(params)
```

The use case passes the resulting `ListQuery` straight to `get_paginated_list(session, page, size, query=list_query)`, which builds the `WHERE`/`ORDER BY` clauses and runs a matching `COUNT` for `total`.

- **Paging:** `page` runs from 1 to `MAX_PAGE` (100 000) and `size` from 1 to 100; anything outside answers 422. The ceiling on `page` keeps `(page - 1) * size` inside the bigint `OFFSET` is bound as, which would otherwise overflow in the driver and answer 500.
- **Errors:** a field outside the allowlist, `date_from` after `date_to`, a period requested against a column the model doesn't have, or a `search` term against a repository with no `searchable_fields`, all raise `FilteringError`, mapped to HTTP 400.
- **Period bounds:** `date_from` and `date_to` take a datetime or a bare date (`2026-09-24`). A bare `date_from` is the start of that day; a bare `date_to` is the whole of that day, bound as `< next midnight`, so `date_from=2026-09-24&date_to=2026-09-24` selects one day. A datetime `date_to` stays inclusive. Bare dates and naive datetimes are read in `ListQuery.local_timezone`, UTC unless a project whose users count days in a local calendar sets it; an offset-aware value keeps its own offset, so a client may mix the two. Both bounds are converted to UTC instants before they are compared or bound, matching the `DateTime(timezone=True)` columns every timestamp in this project uses. A `Date` column is compared with days: a datetime bound counts as the day it falls on in `local_timezone`, and `date_to` is inclusive. A bound outside the calendar (`date_to=9999-12-31`, whose next midnight does not exist) is a `FilteringError`, not a 500.
- **Ordering:** `ListQuery.build_order_by` always appends the primary key after the requested sort column. Without that tiebreaker, limit/offset pagination over a non-unique sort column silently duplicates and skips rows between pages. NULLs sort last in either direction: `NULLS LAST` is added when the column may be NULL. On a `NOT NULL` column it is left out, because `DESC NULLS LAST` keeps PostgreSQL from scanning a plain index backwards.

### Bounded Inputs

Every string a client sends carries a `max_length` and every integer a `maximum`, in the body, the query, the path and the headers alike. A `Text` column has no ceiling of its own, so a field without a schema bound stores whatever the request body carries; an integer past the column's range reaches asyncpg, which refuses to encode it, and the request answers 500 instead of 422. Choose the bound from the domain and never above the column. Passwords use `Password` and signed one-time tokens `OneTimeToken` (`src/core/schemas.py`). `tests/unit/src/main/test_input_bounds.py` walks the OpenAPI schema and fails on any unbounded input. Text is stored as typed: a client renders it as plain text, never as HTML.

### Advisory Transaction Locks
Use PostgreSQL advisory transaction locks to serialize critical sections without row-level locking.

- **Where:** `BaseRepository.xact_lock` / `BaseRepository.try_xact_lock`.
- **How it works:** locks are held only for the current transaction; they release automatically on commit/rollback.
- **When to use `xact_lock`:** when you must block until the lock is acquired (e.g., prevent duplicate workflow execution).
- **When to use `try_xact_lock`:** when you want a non-blocking check and a boolean result (e.g., skip work if already running).
- **Keying:** pass a string key; the repository namespaces it by model (`<table>:<key>`) before hashing to a 64-bit advisory lock key.

## Object-level authorization (ownership)

Role → permission (`require_permission`) answers "may this role use this
feature". It does not answer "may this caller touch THIS object" — the gap
behind BOLA, the top item of the OWASP API Top 10.

The reference guard is `require_self_or_permission(path_param, fallback)`
(`src/user/auth/permissions/ownership.py`), applied to `GET /v1/users/{user_id}`:
the caller passes when the id is their own, or when their role holds the
fallback permission. Failure answers **404**, never 403 — a foreign id must be
indistinguishable from a nonexistent one.

Porting the rule to a domain entity with an `owner_id` column: load the object
in the UseCase, or in the service method a read goes through, compare the field
against the caller, raise `InstanceNotFoundException` on mismatch. The route gets
an object that is already checked. Use the dependency form only when
ownership is visible right in the path. Every endpoint that takes a foreign
identifier must carry a test proving "foreign object → 404".

`src/note/` (`policies.ensure_note_view_access`, used by
`NoteService.get_visible`, and `policies.ensure_note_manage_access`, used by the
update/delete UseCases) is the worked example of the `owner_id` variant: same
404-on-mismatch rule, with the role permissions `VIEW_NOTES` / `MANAGE_NOTES` as
the escape hatch for roles that may reach another user's object.

## Project Layout

```
├── .github/              # CI/CD workflows and their scripts
├── docs/readme/          # Documentation by topic
├── docs/src/             # Protocol documents beside the paths of the code they describe
├── infra/
│   ├── ansible/          # Server provisioning
│   ├── backup/           # pgBackRest configuration and scripts
│   ├── deploy/           # deploy.sh, the single deploy path
│   ├── docker/           # Production and development Dockerfiles
│   ├── nginx/            # Server configuration, error pages, headers, TLS example
│   ├── postgres/         # Image and server configuration
│   ├── requirements/     # Direct dependencies (*.in) and lockfiles (*.txt)
│   ├── resources/        # Container and PostgreSQL sizing per server size
│   └── docker-compose*.yml  # Base, development overlay, throwaway test stack
├── loggers/              # Logging configuration
├── migrations/           # Alembic environment and versions
├── models/               # Imports every SQLAlchemy model, for Alembic
├── scripts/app/          # Scripts that run inside the application (create_admin.py)
├── scripts/ops/          # Tools for the host, the deploy and CI
├── src/
│   ├── core/             # Shared by every module; knows none of them
│   │   ├── auth/         # Tokens, sessions, cookies, CSRF, for any realm
│   │   ├── cache/        # Cache protocol, key versions, route caching
│   │   ├── database/     # Engine, unit of work, base repositories, list queries
│   │   ├── email_service/  # Mailer, templates, mail tasks
│   │   ├── errors/       # Exceptions, codes, handlers, log scrubbing
│   │   ├── http/         # Client for third-party APIs
│   │   ├── limiter/      # Rate limiting
│   │   ├── outbox/       # Tasks queued in the caller's transaction
│   │   ├── pagination/   # Page and list parameters
│   │   ├── redis/        # Redis clients and outage reports
│   │   ├── storage/      # S3 adapter
│   │   └── utils/
│   ├── event_log/        # Who did what: table, writer, read endpoint
│   ├── main/             # Settings, application factory, router mounting, lifespan
│   ├── note/             # Sample module to copy
│   ├── system/           # Probes and server time
│   └── user/             # Accounts; auth/ is the user realm, permissions included
├── taskiq_worker/        # Broker, scheduler, worker entry point and its providers
└── tests/
    ├── contract/redis/   # Lua scripts on the fake and on a real Redis
    ├── factories/  fakes/  helpers/
    ├── integration/      # Needs PostgreSQL and Redis
    └── unit/             # src/ mirrors the code; the rest checks infra and scripts
```

Inside a module, each file has one job: `models.py`, `repositories.py`, `schemas.py`,
`services.py` (reads and domain rules), `usecases/` (one scenario per file),
`policies.py` (rules as pure functions), `events.py`, `dependencies.py` (providers) and
`routers.py`. To add one, follow [new-module.md](new-module.md).
