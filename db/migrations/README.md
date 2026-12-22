# Database migrations

[Alembic](https://alembic.sqlalchemy.org/) migrations for the raw,
dimension and analytics-layer tables. Run them from the project root:

```bash
alembic upgrade head      # apply every migration
alembic current           # show the revision the database is at
alembic downgrade -1      # undo the latest migration
```

## Migrations are hand-written

There are no SQLAlchemy ORM models: the pipeline reads and writes through
SQL with psycopg. So `env.py` sets `target_metadata = None`, and Alembic
has nothing to autogenerate from. `alembic revision --autogenerate` and
`alembic check` stop with an error rather than comparing the database to
an empty model and proposing to drop every table (BKL-024).

To add a migration:

```bash
alembic revision -m "add analytics.something table"
```

Then fill in both `upgrade()` and `downgrade()` in the new file under
`versions/`, with `op.create_table`, `op.create_index` or `op.execute` for
SQL that Alembic has no operation for (TimescaleDB hypertables, for
example). Check it both ways before opening a PR:

```bash
alembic upgrade head && alembic downgrade -1 && alembic upgrade head
```

## Why Alembic and not the postgres-init script?

The `postgres-init/` SQL files run only once, on first container start. That's
fine for extensions and schemas, but unsuitable for tables that evolve over
the life of the project. Alembic gives versioned, reversible, reviewable
schema changes — the same `up/down` discipline used in production systems.
