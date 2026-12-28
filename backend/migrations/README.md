# Migrations

Alembic owns the schema from now on. `app/db.init_db()` still creates the tables
when the database is empty (that is how the live server bootstrapped), so there
are two cases:

**A database that already has the tables** (the current Neon database, or a
local `mh_ai.db`) has no `alembic_version` row yet. Mark it as current once:

    cd backend
    DATABASE_URL=... alembic stamp head

**A brand-new database** needs the schema:

    cd backend
    DATABASE_URL=... alembic upgrade head

After that, every schema change is a new revision:

    cd backend
    alembic revision --autogenerate -m "add table X"
    alembic upgrade head

`alembic upgrade head` is safe to run on every deploy: it does nothing when the
database is already current.
