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
python -m alembic upgrade head
python -m app.seed
python -m uvicorn app.main:app --reload
```

The API runs on the host, so its database URL uses `127.0.0.1:5433`. If you later run the API in a container on the same Compose network, use `db:5432` instead: `localhost` inside a container refers to that container. Compose currently runs PostgreSQL only.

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

The initial revision is an empty baseline. Later revisions create `room_types` and `daily_inventory`. Alembic uses its `alembic_version` table to track the applied revision. To inspect the current revision, run `python -m alembic current`.

For future changes, define models using `Base` from `app.database` and import their modules in `alembic/env.py` so Alembic can see their metadata. With the database upgraded to the current head, generate a migration:

```powershell
python -m alembic revision --autogenerate -m "describe change"
```

Review and edit the generated upgrade and downgrade operations before applying them with `python -m alembic upgrade head`. Autogeneration does not detect every schema change and is not a substitute for reviewing migrations.

## Room types and development seed

After applying migrations, run `python -m app.seed` to insert standard, deluxe, and suite room types. The command is repeatable: names that already exist are left unchanged, including their descriptions and active status. This seed is intended for development.

`GET /room-types` returns only active room types, ordered by ID. Each item includes `id`, `name`, `description`, and `active`.

## Daily inventory development seed

After applying migrations and seeding room types, choose the first and last nights and a capacity for new rows:

```powershell
python -m app.seed_inventory --start 2026-12-15 --end 2026-12-21 --capacity 5
```

The range includes both dates. The command inserts one row for each existing room type and each night, with zero reserved rooms. Existing rows keep their capacity and reserved count, even when you rerun the command with a different capacity. Available rooms for a night are capacity minus reserved.

## Availability

Send `GET /availability` with `room_type_id`, `check_in`, and `check_out`. Use `YYYY-MM-DD` for dates.

```text
GET /availability?room_type_id=1&check_in=2026-12-15&check_out=2026-12-18
```

The endpoint includes the check-in night and excludes the check-out date. It returns the smallest nightly count (capacity minus reserved). Nightly counts of 3, 1, and 4 produce `{"available": 1}`. A count of zero means at least one night is sold out.

A stay must be between 1 and 30 nights. Invalid dates and stay lengths return HTTP 422. An unknown room type or missing inventory for any requested night returns HTTP 404 with an explanation.

Availability is a snapshot. Checking it does not reserve rooms, and the count can change before a reservation is made.

## PostgreSQL tests

The room type, daily inventory, and availability tests use transactions that are rolled back after each test. Create a **separate test database** and point `TEST_DATABASE_URL` to it; do not use a production database. Apply migrations to that database before running pytest. For example, if your configured PostgreSQL user is `hotel`, create an empty `hotel_test` database and run:

```powershell
docker compose exec db createdb -U hotel hotel_test
$env:TEST_DATABASE_URL = "postgresql+psycopg://hotel:YOUR_PASSWORD@127.0.0.1:5433/hotel_test"
$previousDatabaseUrl = $env:DATABASE_URL
$env:DATABASE_URL = $env:TEST_DATABASE_URL
python -m alembic upgrade head
$env:DATABASE_URL = $previousDatabaseUrl
python -m pytest
```

URL-encode special characters in the password. If `TEST_DATABASE_URL` is not set, the PostgreSQL tests are skipped. The health endpoint tests do not need a database.


