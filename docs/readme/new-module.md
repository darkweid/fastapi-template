# Adding a Domain Module

`src/note/` is the sample to copy: create, read, list, update and delete with an
owner, permissions, search, an event log and tests. `src/user` and `src/core/auth` are
the authentication layer and are not copied; a second class of principal is
[an auth realm](auth-realms.md).

The commands below add a module `project` with an entity `Project` at
`/v1/projects`. Take another word that is not part of an existing name, singular,
and replace it everywhere. The dev stack must be running for steps 5 and 6
(`make run-dev`), and the virtualenv active for the tests.

## 1. Copy the sample

```bash
cp -r src/note src/project
cp -r tests/unit/src/note tests/unit/src/project
cp -r tests/integration/src/note tests/integration/src/project
cp tests/factories/note_factory.py tests/factories/project_factory.py
find src/project tests/*/src/project -name '*note*.py' |
  while read -r file; do mv "$file" "${file//note/project}"; done
find src/project tests/*/src/project tests/factories/project_factory.py -name '*.py' |
  xargs perl -pi -e 's/note/project/g; s/Note/Project/g; s/NOTE/PROJECT/g'
```

The plural is made by adding `s`. For a word like `category`, correct the table name,
the unit of work property, the URL and the permission names by hand.

## 2. Wire it in

Each line lives outside the module. The order matters for the first two: the module
reads both when it is imported.

1. `src/event_log/enums.py`, in `ObjectType`: what the module's events are about. The
   column is text, so a new member needs no migration.

   ```python
   PROJECT = "project"
   ```

2. `src/user/auth/permissions/enum.py`, in `Permission`. `ADMIN` holds every
   permission; grant them to another role in `ROLE_PERMISSIONS` (`role_matrix.py`
   beside it) if it needs them.

   ```python
   VIEW_PROJECTS = "view_projects"
   MANAGE_PROJECTS = "manage_projects"
   ```

3. `models/__init__.py`: Alembic finds tables through this package, and a model missing
   here gives an empty migration without an error.
   `tests/unit/test_models_registration.py` fails on one.

   ```python
   from src.project.models import Project as Project
   ```

4. `src/core/database/uow/application.py`, a property of `ApplicationUnitOfWork` (import
   `ProjectRepository` at the top):

   ```python
   @property
   def projects(self) -> ProjectRepository:
       return self._get_repository(ProjectRepository)
   ```

5. `src/main/presentation.py`, in `include_routers` (import
   `from src.project import routers as project_routers`):

   ```python
   v1_router.include_router(
       project_routers.router, prefix="/projects", tags=["Projects"]
   )
   ```

## 3. Check that it works

```bash
TESTING=true pytest tests/unit/src/project tests/unit/src/event_log \
  tests/unit/test_models_registration.py tests/unit/test_import_direction.py
```

`http://localhost:8000/docs` lists the new routes after the dev server reloads.

## 4. Make it yours

Change the columns in `models.py`, then the schemas, the use cases and the tests that
name them. Rules that keep the copy correct:

- Every string and integer a client sends has an upper bound
  ([Bounded inputs](architecture.md#bounded-inputs)).
- `searchable_fields` and `sortable_fields` in `repositories.py` list what a client may
  search and sort by ([List queries](architecture.md#list-queries-search-sort-date-range)).
- A use case that changes state publishes an event declared in `events.py` before its
  commit ([event-log.md](event-log.md)). An event nothing publishes fails
  `tests/unit/src/event_log/test_catalog.py`.
- An endpoint that takes the id of an object checks the owner or a permission and answers
  404 for somebody else's ([Object-level authorization](architecture.md#object-level-authorization-ownership)).
- A route that anyone can call, or that is expensive, gets a `RateLimiter`.
- A module with background tasks declares them in `tasks.py` and is imported in
  `taskiq_worker/app.py`.

## 5. Create the migration

```bash
make migration m="add projects"
make migrate
```

Read the new file in `migrations/versions/` before you apply it. An empty `upgrade()`
means the import of step 2.3 is missing. Then run `make lint`, `make test` and
`make test-integration`; the copied integration tests need the table. The first `make lint`
fails once while it reformats the copied files: longer names move line breaks.

## 6. Delete the sample

Once your first module stands on its own:

```bash
bash scripts/ops/remove_note.sh
make migration m="drop notes"
make migrate
```

The script removes `src/note`, its unit and integration tests,
`tests/factories/note_factory.py` and the lines of step 2 that name them. It fails and
prints the line if something of yours still uses the module.
