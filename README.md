# Hotel Booking API

A starting point for a hotel booking API built with FastAPI and PostgreSQL.

## Setup (Windows PowerShell)

Install Python and Docker Desktop, then start Docker Desktop. From the project directory:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `.env` and replace `change_me` in both `POSTGRES_PASSWORD` and `DATABASE_URL` with the same local development password. URL-encode any special characters in the password within `DATABASE_URL`. Do not commit `.env` or use these example credentials in production.

If PowerShell blocks activation, invoke `.\.venv\Scripts\python.exe` directly in place of `python`.

## Run

```powershell
docker compose up -d
python -m uvicorn app.main:app --reload
```

The API runs on the host, so its database URL uses `localhost:5432`. If you later run the API in a container on the same Compose network, use `db:5432` instead: `localhost` inside a container refers to that container. Compose currently runs PostgreSQL only.

Visit http://127.0.0.1:8000/health for the API health check, http://127.0.0.1:8000/health/database to check the database connection, and http://127.0.0.1:8000/docs for API documentation. The database check returns HTTP 503 with a generic message if it cannot connect.

To check connectivity from PowerShell with the API running:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health/database
```

To stop PostgreSQL, run `docker compose down`. Data remains in the named `postgres_data` volume. PostgreSQL initializes its user, password, and database only when the volume is first created; changing those variables later does not update an existing database.

## Test

```powershell
python -m pytest
```

The database endpoint tests use a substitute session and do not require Docker. Use the connectivity check above to verify a real PostgreSQL connection.

## Database migrations

With PostgreSQL running and `DATABASE_URL` configured in `.env`, apply all migrations before starting the API:

```powershell
python -m alembic upgrade head
```

The initial revision is an empty baseline. Alembic creates its `alembic_version` table to track the applied revision; it does not create application tables yet. To inspect the current revision, run `python -m alembic current`.

For future changes, define models using `Base` from `app.database` and import their modules in `alembic/env.py` so Alembic can see their metadata. With the database upgraded to the current head, generate a migration:

```powershell
python -m alembic revision --autogenerate -m "describe change"
```

Review and edit the generated upgrade and downgrade operations before applying them with `python -m alembic upgrade head`. Autogeneration does not detect every schema change and is not a substitute for reviewing migrations.
