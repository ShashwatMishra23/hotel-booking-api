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

The initial revision is an empty baseline. Later revisions create `room_types`, `daily_inventory`, `booking_requests`, `reservations`, `partners`, and `outbox_events`. Alembic uses its `alembic_version` table to track the applied revision. To inspect the current revision, run `python -m alembic current`.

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

### Partner authentication

Booking and reservation endpoints require an `Authorization: Bearer <credential>` header. Health, room types, and availability are public. Missing or invalid credentials return HTTP 401. A valid credential identifies the partner, and the API uses that identity for booking ownership and idempotency. Booking details supplied in the body cannot select the owner. A valid partner looking up or cancelling a different partner's booking receives HTTP 404.

After applying migrations, provision a development partner from PowerShell. Capture the generated credential so it stays off the screen and out of command history.

```powershell
$partnerCredential = python -m app.provision_partner demo-partner
$partnerHeaders = @{ Authorization = "Bearer $partnerCredential" }
```

Pass `$partnerHeaders` to your HTTP client and include a separate `Idempotency-Key` for each new booking. Provision a second partner with a different ID to try the cross-partner check. If you have bookings created before this migration, provision `development-client` to access them. The migration preserves existing owners and leaves them without credentials until explicitly provisioned.

Rotate a credential using the same partner ID. The old credential stops working for new requests as soon as the change commits. The partner keeps its bookings and idempotency keys.

```powershell
$replacementCredential = python -m app.provision_partner demo-partner --rotate
if ($LASTEXITCODE -eq 0) {
    $partnerCredential = $replacementCredential
    $partnerHeaders = @{ Authorization = "Bearer $partnerCredential" }
}
Remove-Variable replacementCredential
```

The command generates a 256-bit random credential and returns it once. PostgreSQL stores only its SHA-256 digest. Keep credentials out of source control, shell transcripts, and HTTP header logs. Use HTTPS outside loopback. This demo uses one long-lived bearer credential per partner, with no automatic expiry, rate limiting, or per-operation permissions. Anyone holding the credential can act as that partner. Requests authenticated before rotation may finish.

### Submit a booking request

Send `POST /booking-requests` with the partner's bearer credential, an `Idempotency-Key` header (1–255 characters, including at least one non-whitespace character) and a JSON body:

```json
{"room_type_id": 1, "check_in": "2026-12-15", "check_out": "2026-12-18", "quantity": 2}
```

The stay includes check-in and excludes check-out. It must span 1–30 nights, and quantity must be a positive integer. An unknown or inactive room type returns HTTP 404. Invalid input returns HTTP 422. Keys are scoped to the client. A matching retry returns HTTP 200, and reusing the same key with different booking details returns HTTP 409.

HTTP 202 means the server committed a `PENDING` booking request and its `booking.requested` outbox event in one transaction. The event payload contains the booking request ID.

```json
{"id": 42, "status": "PENDING", "reservation_id": null, "rejection_reason": null, "status_url": "/booking-requests/42"}
```

Accepted requests start as `PENDING`. The worker records the outcome, and an operator can flag an exhausted technical failure for review. Use `status_url` to look up the request. Intake leaves inventory and reservations untouched.

If the response is lost, resubmit the same details and key. A matching replay returns HTTP 200 with the same request ID, status URL, and current result. This includes the reservation ID if the booking is already confirmed. Concurrent submissions with the same key wait for the first transaction to finish. They share its request and outbox event if it commits. If intake rolls back, neither record is saved, the API does not return HTTP 202, and a retry can claim the key.

### Run the outbox publisher

After applying migrations, start the publisher in a separate process from the API. Set `SQS_QUEUE_URL` to a standard SQS queue URL. Boto3 uses its standard credential chain, such as an IAM role, a shared profile selected by `AWS_PROFILE`, or AWS credential environment variables. Use a principal with `sqs:SendMessage` permission on the queue. Set `AWS_REGION` or `AWS_DEFAULT_REGION` to the queue's region, or configure the region in the selected AWS profile.

```powershell
$env:SQS_QUEUE_URL = "<standard SQS queue URL>"
python -m app.outbox_publisher
```

The publisher locks one eligible event at a time with `FOR UPDATE SKIP LOCKED`. It sends a JSON message and records the attempt in PostgreSQL. On success it sets `published_at`. On a queue error it stores the error code and leaves the event eligible for retry after a 10-second delay.

```json
{"event_id": 17, "event_type": "booking.requested", "payload": {"booking_request_id": 42}}
```

If SQS accepts a message and the publisher crashes before PostgreSQL commits `published_at`, the event remains unpublished in PostgreSQL. A later attempt may send the same message again with the same `event_id`. Standard SQS can also deliver a message more than once. The worker handles duplicates through the booking service, which locks the request by ID and returns the stored result for an already processed request.

For local testing, use the Botocore `Stubber` tests with a migrated PostgreSQL test database as described below. The stub intercepts SQS calls locally, so the tests need no AWS credentials, queue, or paid resources.

```powershell
python -m pytest -q tests/test_outbox_publisher.py
```

### Run the booking worker

After applying migrations, run the API, publisher, and worker as separate processes. The publisher and worker share `SQS_QUEUE_URL` and the AWS region configuration. The worker's AWS principal needs `sqs:ReceiveMessage` and `sqs:DeleteMessage` on the queue.

```powershell
$env:BOOKING_WORKER_CONCURRENCY = "2"
$env:BOOKING_WORKER_VISIBILITY_TIMEOUT = "60"
python -m app.booking_worker
```

The demo defaults to two concurrent polling threads per process, a 60-second visibility timeout, and a five-second long poll. Set visibility longer than the expected processing time, including time spent waiting for database locks. Ctrl+C or SIGTERM stops polling and lets in-progress transactions and acknowledgements finish. Messages received during shutdown that have yet to start processing become available when their visibility timeout expires.

The worker commits the booking result before deleting the SQS message. Confirmation and business rejection both count as processed results. A request can be rejected for missing inventory, insufficient capacity, or a room type deactivated after intake. A database or SQS acknowledgement failure leaves the message unacknowledged for redelivery. If the worker crashes after committing and before deleting, a repeat delivery returns the stored result and leaves inventory as it was.

#### Local SQS-compatible queue

With Docker running, start [ElasticMQ](https://github.com/softwaremill/elasticmq) on loopback in a separate terminal.

```powershell
docker run --rm -p 127.0.0.1:9324:9324 softwaremill/elasticmq-native:latest
```

In PowerShell, activate the project environment as shown in Setup, then create the local standard queue. Use these same endpoint, credentials, region, and queue URL settings in the publisher and worker terminals.

```powershell
$env:AWS_ENDPOINT_URL_SQS = "http://localhost:9324"
$env:AWS_REGION = "us-east-1"
$env:AWS_ACCESS_KEY_ID = "local"
$env:AWS_SECRET_ACCESS_KEY = "local"
$env:SQS_QUEUE_URL = python -c "import boto3; print(boto3.client('sqs', region_name='us-east-1').create_queue(QueueName='booking-requests')['QueueUrl'])"
```

Use the same migrated PostgreSQL database for the API, publisher, and worker. After submitting a booking, follow `status_url` to see the result. The worker tests also run with PostgreSQL and a stubbed SQS client, without Docker for the queue or an AWS account.

```powershell
python -m pytest -q tests/test_booking_worker.py
```

### Recover failed booking requests

Create a standard dead-letter queue named `booking-requests-dlq` in the same AWS account and Region as the source queue. In the source queue's SQS configuration, select the dead-letter queue and set **Maximum receives to 5** (`maxReceiveCount`). For the demo, use four days of retention on the source and 14 days on the DLQ. Standard SQS retention counts from the original enqueue time. Watch the DLQ's `ApproximateNumberOfMessagesVisible` metric to detect messages that need attention. [AWS dead-letter queue setup](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html)

A room with insufficient capacity is a business rejection. The worker commits `REJECTED` with `INSUFFICIENT_INVENTORY` and acknowledges the message. A database outage is a technical failure. The worker leaves the message unacknowledged, and SQS retries after visibility expires. The booking stays `PENDING` while those retries run. SQS moves exhausted messages to the DLQ. Once PostgreSQL is reachable, an operator can mark a still-pending request `NEEDS_REVIEW` after confirming its message is in the DLQ.

1. Inspect the message in the DLQ and record its `event_id` and `payload.booking_request_id`. Match those IDs to the worker logs, which also show the SQS message ID, approximate receive count, and failure category. A malformed message without matching IDs requires separate investigation. Use the DLQ for inspection because receiving messages from the source queue counts toward its retry limit.
2. With `DATABASE_URL` pointing to the same database as the worker, inspect the request and match the event to its outbox history. Then mark the request for review. If the worker already committed a confirmation or rejection before an acknowledgement failure, this command returns that outcome without changing it.

   ```powershell
   python -m app.booking_recovery inspect 42
   python -m app.booking_recovery mark-review 42 17
   ```

3. Fix the technical cause, then replay that request with the same IDs. The command calls the booking service directly in a single transaction. It rolls back to `NEEDS_REVIEW` if the replay fails. Repeating a committed replay returns the existing result, and a late source-queue delivery uses the same request lock and reservation uniqueness constraint.

   ```powershell
   python -m app.booking_recovery replay 42 17
   ```

4. After verifying a committed `CONFIRMED` or `REJECTED` result, delete the corresponding DLQ message. Keep it for investigation if recovery fails. Inspect each message individually so unrelated bookings stay in the DLQ.

An unpublished outbox event has yet to reach SQS, so the source queue's retry limit does not apply to it. Use `inspect` to check `published_at`, `attempt_count`, and `last_error`. The publisher keeps retrying the event while the operator resolves the publication problem.

### Look up a booking request or reservation

Follow `status_url` with an authenticated GET. The lookup returns HTTP 200 with `id`, `status`, `reservation_id`, and `rejection_reason`. A previously confirmed booking returns a reservation ID.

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

A reservation's status is `CONFIRMED` or `CANCELLED`, and its creation timestamp includes a timezone. Both lookups limit results to bookings owned by the authenticated partner. Unknown IDs and records owned by a different client return HTTP 404 with `{"detail":"Booking request not found"}` or `{"detail":"Reservation not found"}`. Invalid path IDs, such as zero or non-numeric values, return HTTP 422.

### Cancel a reservation

Send `POST /reservations/{reservation_id}/cancel` with no body. Use the partner's bearer credential. The cancellation uses the same ownership check as the reservation lookup. HTTP 200 returns the reservation in the same shape as the GET endpoint, with `status: "CANCELLED"`. Repeating the cancellation returns that state even after check-in, without releasing inventory again. The original booking request retains its recorded booking outcome.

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

### Run the overbooking test

After setting `TEST_DATABASE_URL` and migrating the dedicated PostgreSQL test database as shown above, run:

```powershell
python -m pytest -v tests/test_booking_operation.py -k test_concurrent_booking_prevents_overbooking
```

The test sends 100 concurrent requests with unique idempotency keys for the same two-night stay, with capacity for five rooms per night. It waits for all requests, checks for five confirmations and 95 inventory rejections, then verifies both nightly inventory rows and the five matching PostgreSQL reservations. The test creates and cleans up its own room and inventory, so no seed data or running API server is needed.
