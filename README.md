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

The initial revision is an empty baseline. Later revisions create `room_types`, `daily_inventory`, `booking_requests`, and `reservations`. Alembic uses its `alembic_version` table to track the applied revision. To inspect the current revision, run `python -m alembic current`.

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

## Booking requests and reservations

A booking request records a booking attempt and its outcome, including pending, rejected, and review cases that may never create a reservation. The idempotency key is unique per client, and the request fingerprint lets the booking handler compare the details of a retry with the original. A reservation records a booking that was created. Each request can have at most one reservation, and cancelling it preserves the original request and its outcome.

Both tables reference a room type and require a positive quantity and a check-out date after check-in. Booking requests start as `PENDING` and may become `CONFIRMED`, `REJECTED`, or `NEEDS_REVIEW`. Reservations start as `CONFIRMED` and may become `CANCELLED`.

The default client ID, `development-client`, is shared by local development requests. It is a fixed placeholder and does not provide production authentication or identify individual callers.

### Submit a booking request

Send `POST /booking-requests` with an `Idempotency-Key` header (1–255 characters, including at least one non-whitespace character) and a JSON body:

```json
{"room_type_id": 1, "check_in": "2026-12-15", "check_out": "2026-12-18", "quantity": 2}
```

The stay includes check-in and excludes check-out. It must span 1–30 nights, and quantity must be a positive integer. An unknown or inactive room type returns HTTP 404. Invalid input returns HTTP 422. Keys are scoped to the client. A matching retry returns HTTP 200, and reusing the same key with different booking details returns HTTP 409.

HTTP 201 indicates that a booking request was recorded. The response contains `id`, `status`, `reservation_id`, and `rejection_reason`. A `CONFIRMED` response includes a reservation ID. A `REJECTED` response has a null reservation ID and a reason of `MISSING_INVENTORY` or `INSUFFICIENT_INVENTORY`.

1. The server validates the input and hashes the normalized room type ID, dates, and quantity.
2. Inside the transaction, it tries to insert a `PENDING` request with `ON CONFLICT DO NOTHING` against the unique client and key constraint. If a concurrent insert owns the key, PostgreSQL waits for that transaction to finish.
3. If a request already owns the key, a fresh read returns its current result for a matching fingerprint or HTTP 409 for different details. The replay does not recheck room availability or allocate inventory.
4. If the insert succeeds, the server checks and locks the active room type, then locks the inventory rows in ascending stay-date order with `SELECT ... FOR UPDATE`.
5. If every night has space, it increments the reserved count for each night, creates one reservation, and records `CONFIRMED`. Otherwise, it records `REJECTED` and leaves all inventory counts unchanged.
6. Exiting the transaction commits all writes and releases the locks. An exception rolls back all writes and releases the locks, so the key is available for another attempt. The operation makes no external service calls inside the transaction.

If the original transaction commits but its HTTP response is lost, resubmit the same details and key. The server returns HTTP 200 with the same booking request ID and its saved result, including the original reservation ID if confirmed. If the original transaction rolled back, the retry can claim the key and process the booking.

If two requests with different keys compete for the last room, the first to lock the inventory row can confirm. The second waits for that lock. Under PostgreSQL's default Read Committed isolation, it then reads the committed reserved count and records a rejection. If the first request rolls back, the second can still claim the available room.

### Look up a booking request or reservation

`GET /booking-requests/{request_id}` returns HTTP 200 with the same fields as the submission response. Use the `id` from `POST /booking-requests` as `request_id`.

```json
{"id": 42, "status": "CONFIRMED", "reservation_id": 17, "rejection_reason": null}
```

A rejected request has `status: "REJECTED"`, a null `reservation_id`, and a `rejection_reason` such as `"INSUFFICIENT_INVENTORY"`. The request status can also be `PENDING` or `NEEDS_REVIEW`.

`GET /reservations/{reservation_id}` returns HTTP 200 with the reservation and its originating `booking_request_id`. Use the `reservation_id` from the booking request response.

```json
{
  "id": 17,
  "booking_request_id": 42,
  "room_type_id": 1,
  "check_in": "2026-12-15",
  "check_out": "2026-12-18",
  "quantity": 2,
  "status": "CONFIRMED",
  "created_at": "2026-12-05T10:30:00Z"
}
```

A reservation's status is `CONFIRMED` or `CANCELLED`, and its creation timestamp includes a timezone. Both lookups scope results to the fixed development client using the booking request's owner. Unknown IDs and records owned by a different client return HTTP 404 with `{"detail":"Booking request not found"}` or `{"detail":"Reservation not found"}`. Invalid path IDs, such as zero or non-numeric values, return HTTP 422.

### Cancel a reservation

Send `POST /reservations/{reservation_id}/cancel` with no body. The request uses the fixed development client and the same ownership check as the reservation lookup. HTTP 200 returns the reservation in the same shape as the GET endpoint, with `status: "CANCELLED"`. Repeating the cancellation returns that state even after check-in, without releasing inventory again. The original booking request retains its recorded booking outcome.

A confirmed reservation can be cancelled only when the hotel's local calendar date is earlier than `check_in`. The server determines today from its current clock in the IANA timezone configured by `HOTEL_TIMEZONE` in `.env` (for example, `Asia/Kolkata`). The default is `UTC`. The cutoff is midnight at the start of check-in day in that timezone, regardless of the caller's timezone.

The transaction locks the reservation before reading its status, then locks the inventory rows in ascending stay-date order, just as booking does. It releases the reservation's quantity for every night and records `CANCELLED` together. Unknown reservations and reservations owned by a different client return HTTP 404. A first cancellation on or after check-in, or inventory that cannot be released consistently, returns HTTP 409 with an explanation.

## PostgreSQL tests

The room type, daily inventory, availability, and booking constraint tests use transactions that are rolled back after each test. The concurrency tests use separate committed transactions and clean up their test rooms afterward. The booking migration test creates and drops an isolated schema, so the test database user needs permission to create schemas. Create a **separate test database** and point `TEST_DATABASE_URL` to it; do not use a production database. Apply migrations to that database before running pytest. For example, if your configured PostgreSQL user is `hotel`, create an empty `hotel_test` database and run:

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


