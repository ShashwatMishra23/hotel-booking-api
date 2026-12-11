# Hotel Booking API

This FastAPI service lets hotel partners check room availability, submit bookings, look up booking outcomes, and cancel reservations before check-in. PostgreSQL stores nightly inventory and booking state. An outbox publisher sends booking requests to a standard SQS queue, and a separate worker confirms or rejects them.

This is a development project. It uses a single hotel's inventory and long-lived bearer credentials scoped to each partner. Payments, pricing, guest profiles, a customer UI, webhook delivery, credential expiry, and rate limiting are outside the current scope. Availability is a snapshot and can change before the worker processes a request.

## Architecture

~~~mermaid
flowchart LR
    partner[Partner client] -->|HTTP requests| api[FastAPI]
    api -->|Reads and transactional writes| db[(PostgreSQL)]
    publisher[Outbox publisher] -->|Reads booking.requested events| db
    publisher -->|Sends booking.requested| queue[Standard SQS or local ElasticMQ]
    worker[Booking worker] -->|Receives and acknowledges| queue
    worker -->|Commits outcome, inventory and outbox event| db
~~~

The API, publisher, and worker run as separate Python processes. Compose runs the API and frontend, PostgreSQL, ElasticMQ, a publisher, and a worker. Outcome events stay in PostgreSQL and the publisher forwards only `booking.requested`.

## Start the full demo with Docker Compose

With Docker Desktop running in Linux container mode, run this from the project root:

~~~powershell
docker compose up --build -d
~~~

Open [the Booking Console](http://127.0.0.1:8081/demo) after the API becomes healthy. The frontend is served by the API. The init service applies migrations, seeds the demo inventory, and waits for the local ElasticMQ queue before the API, publisher, and worker start. The console uses the demo partner when opened at the published loopback address. The partner API continues to require bearer credentials.

Compose can start with its development defaults. An existing `.env` can override the PostgreSQL settings and hotel timezone. Use `BOOKING_HTTP_PORT` or `BOOKING_DB_PORT` to change the default ports 8081 and 5433. Both published ports bind to `127.0.0.1`. The queue uses a private Compose address and requires no AWS account.

Use `docker compose ps -a` to check startup and `docker compose logs init api publisher worker` to inspect service logs. The init container is expected to exit successfully. Run `docker compose down` to stop the demo while keeping PostgreSQL data. ElasticMQ keeps messages in memory and recreates the queue on startup.

## Run the services manually in Windows PowerShell

The commands below use Python 3.13, the version used for verification. You also need PowerShell, Docker Desktop with Docker Compose v2, and free loopback ports 5433 for PostgreSQL, 8000 for the API, and 9324 for ElasticMQ. Start Docker Desktop and run commands from the repository root.

### 1. Prepare Python and local configuration

~~~powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
~~~

If the Python launcher is unavailable, use `python -m venv .venv` with Python 3.13 on your path. If PowerShell blocks activation, use `.\.venv\Scripts\python.exe` in place of `python`. Activate the environment separately in each terminal that runs Python.

In `.env`, replace `change_me` in `POSTGRES_PASSWORD` and `DATABASE_URL` with your chosen local password. URL-encode the password in `DATABASE_URL` if it contains reserved URL characters. Keep `.env` and generated bearer credentials out of source control and terminal transcripts.

- `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_DB` initialize the Compose database. The example uses user and database `hotel`. Changing these values later leaves an existing database and its credentials as they were.
- `DATABASE_URL` connects the host processes to PostgreSQL. Example with a placeholder password — `postgresql+psycopg://hotel:change_me@127.0.0.1:5433/hotel`. PowerShell environment variables take precedence over `.env` values.
- `HOTEL_TIMEZONE` defaults to `UTC`. It sets the cancellation cutoff using the hotel's local calendar date. Use an IANA name such as `Asia/Kolkata`.
- `SQS_QUEUE_URL` is the queue URL shared by the publisher and worker. `AWS_REGION` or `AWS_DEFAULT_REGION` selects its region. For ElasticMQ, use `AWS_ENDPOINT_URL_SQS=http://127.0.0.1:9324` and dummy values `local` for `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`.
- `BOOKING_WORKER_CONCURRENCY` defaults to `2` polling threads. `BOOKING_WORKER_VISIBILITY_TIMEOUT` defaults to `60` seconds. Set visibility longer than booking processing, including waits for database locks.
- `TEST_DATABASE_URL` points pytest at a separate migrated PostgreSQL database.

### 2. Start PostgreSQL, migrate, and seed

Run these commands in a setup terminal. Keep it open for the demo so the date and credential variables remain available.

~~~powershell
docker compose up -d --wait db
python -m alembic upgrade head
python -m alembic current

$firstNight = (Get-Date).Date.AddDays(7)
$seedStart = $firstNight.ToString("yyyy-MM-dd")
$seedEnd = $firstNight.AddDays(7).ToString("yyyy-MM-dd")
python -m app.seed
python -m app.seed_inventory --start $seedStart --end $seedEnd --capacity 5

$partnerCredential = python -m app.provision_partner demo-partner
if ($LASTEXITCODE -ne 0) { throw "Partner credential could not be provisioned." }
$partnerHeaders = @{ Authorization = "Bearer $partnerCredential" }
~~~

The seed commands insert missing room types and nightly inventory. The night range is inclusive and existing rows retain their capacity and reservations. A freshly seeded database has five rooms per night for each of the standard, deluxe, and suite room types.

Provisioning prints a new credential once and stores only its hash. For an existing `demo-partner`, use the credential you kept or rerun the provision command with `--rotate` to replace it. Rotation invalidates the old credential for new requests. If you are opening bookings created before partner authentication, provision the existing `development-client` partner. Use HTTPS outside loopback.

### 3. Start the API

Open a separate terminal in the project root, activate the virtual environment, then run the API in the foreground.

~~~powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
~~~

In the setup terminal, check that the API can query PostgreSQL. The response is `{"status":"ok"}`. Interactive API documentation is available at [localhost:8000/docs](http://127.0.0.1:8000/docs).

~~~powershell
$api = "http://127.0.0.1:8000"
Invoke-RestMethod "$api/health/database"
~~~

### 4. Start the local queue, publisher, and worker

Start an in-memory [ElasticMQ](https://hub.docker.com/r/softwaremill/elasticmq-native/tags) container. Keep it running throughout the demo.

~~~powershell
docker run -d --rm --name hotel-booking-sqs -p 127.0.0.1:9324:9324 softwaremill/elasticmq-native:1.6.15
~~~

In the setup terminal, create the queue once ElasticMQ has started. The credential values below are placeholders for the local emulator.

~~~powershell
$env:AWS_ENDPOINT_URL_SQS = "http://127.0.0.1:9324"
$env:AWS_REGION = "us-east-1"
$env:AWS_ACCESS_KEY_ID = "local"
$env:AWS_SECRET_ACCESS_KEY = "local"
$queueUrl = python -c "import boto3; print(boto3.client('sqs', region_name='us-east-1').create_queue(QueueName='booking-requests')['QueueUrl'])"
if ($LASTEXITCODE -ne 0) { throw "Local queue creation failed." }
$queueUrl
~~~

Add the following lines to `.env` or update entries already present. Replace the example `SQS_QUEUE_URL` with the URL printed above. Use fresh PowerShell terminals for the publisher and worker so they read the intended local settings.

~~~dotenv
AWS_ENDPOINT_URL_SQS=http://127.0.0.1:9324
AWS_REGION=us-east-1
AWS_ACCESS_KEY_ID=local
AWS_SECRET_ACCESS_KEY=local
SQS_QUEUE_URL=http://127.0.0.1:9324/000000000000/booking-requests
~~~

Open two separate terminals in the repository, activate the virtual environment in each, and run one process per terminal.

~~~powershell
# Publisher terminal
python -m app.outbox_publisher
~~~

~~~powershell
# Worker terminal
python -m app.booking_worker
~~~

For an existing AWS standard queue, use its URL, configure Boto3 credentials through a profile or role, and omit the ElasticMQ endpoint and dummy credentials. The publisher requires `sqs:SendMessage`, and the worker requires `sqs:ReceiveMessage` and `sqs:DeleteMessage`.

## Send a batch from the browser

Start the credential-free console in PowerShell from the project root. The launcher uses the local PostgreSQL binaries and initializes a separate, temporary database with migrations, room types, and inventory. It binds to loopback and cleans up the database on normal shutdown.

~~~powershell
.\.venv\Scripts\python.exe -m app.local_demo
~~~

Open [the Booking Console](http://127.0.0.1:8001/demo), select a room type and stay dates, and choose a batch size from 1 to 20. The console defaults to five parallel requests. Select a request in the results panel to see its HTTP status, request ID, and response body. On Windows the launcher looks for PostgreSQL 18 under Program Files. Use `--postgres-bin` for a different installation.

The local console uses a demo partner in its temporary database. The regular partner API still requires authentication. The launcher starts the API, publisher, and worker together and connects them through a local in-memory queue. A 202 shows that the API accepted the request. The page ranks each batch in API acceptance order and automatically displays each booking's latest outcome, including a reason for rejections. Expand **Manage room categories** to add a category or edit the nightly capacity of an existing one for today and the next 45 nights. Capacity cannot be reduced below any night's existing reservations. Each seeded room type starts with five rooms per night. Submit seven one-room bookings for the same unused dates to see five confirmations and two inventory rejections.

## Demo a worker outage and recovery

Use fresh seed inventory with at least one available room for both nights. In the worker terminal, press **Ctrl+C** and wait for the worker to exit. Keep the API, publisher, database, and queue running. Run the following commands in the setup terminal from steps 2–4.

~~~powershell
$room = (Invoke-RestMethod "$api/room-types") | Where-Object name -eq "standard"
$checkIn = $firstNight.ToString("yyyy-MM-dd")
$checkOut = $firstNight.AddDays(2).ToString("yyyy-MM-dd")
$availabilityQuery = "room_type_id=$($room.id)&check_in=$checkIn&check_out=$checkOut"
Invoke-RestMethod "$api/availability?$availabilityQuery"

$headers = $partnerHeaders.Clone()
$headers["Idempotency-Key"] = [guid]::NewGuid().ToString()
$body = @{
    room_type_id = $room.id
    check_in = $checkIn
    check_out = $checkOut
    quantity = 1
} | ConvertTo-Json

$submission = Invoke-WebRequest "$api/booking-requests" -UseBasicParsing -Method Post -Headers $headers -ContentType "application/json" -Body $body
$submission.StatusCode
$accepted = $submission.Content | ConvertFrom-Json
$accepted
~~~

With freshly seeded inventory, availability returns `{"available":5}`. Intake returns HTTP 202 with a generated booking ID. Example response:

~~~json
{"id":42,"status":"PENDING","reservation_id":null,"rejection_reason":null,"status_url":"/booking-requests/42"}
~~~

Check the request while the worker is down. Run `inspect` again if the publisher has yet to pick it up. The booking stays `PENDING` and the `booking.requested` event acquires a `published_at` timestamp once sent.

~~~powershell
Invoke-RestMethod "$api$($accepted.status_url)" -Headers $partnerHeaders
python -m app.booking_recovery inspect $accepted.id
~~~

Restart `python -m app.booking_worker` in the worker terminal. In the setup terminal, poll the **same** booking for up to 90 seconds. If the worker was killed during a receive, the queue can withhold that message until its visibility timeout expires.

~~~powershell
for ($attempt = 0; $attempt -lt 90; $attempt++) {
    $result = Invoke-RestMethod "$api$($accepted.status_url)" -Headers $partnerHeaders
    if ($result.status -ne "PENDING") { break }
    Start-Sleep -Seconds 1
}
$result
if ($result.status -ne "CONFIRMED") { throw "Expected CONFIRMED. Check inventory and publisher/worker logs." }
Invoke-RestMethod "$api/reservations/$($result.reservation_id)" -Headers $partnerHeaders
~~~

Example status after the worker processes the queued message:

~~~json
{"id":42,"status":"CONFIRMED","reservation_id":17,"rejection_reason":null}
~~~

Example reservation returned by the lookup:

~~~json
{"id":17,"booking_request_id":42,"room_type_id":1,"check_in":"2026-12-12","check_out":"2026-12-14","quantity":1,"status":"CONFIRMED","created_at":"2026-12-05T10:30:00Z"}
~~~

Resend the original body and key to see HTTP 200 with the same booking and reservation. To release inventory, cancel the reservation before check-in. The second cancellation also returns `CANCELLED` and inventory is released once.

~~~powershell
$retry = Invoke-WebRequest "$api/booking-requests" -UseBasicParsing -Method Post -Headers $headers -ContentType "application/json" -Body $body
$retry.StatusCode
$retry.Content
$cancelUrl = "$api/reservations/$($result.reservation_id)/cancel"
(Invoke-RestMethod $cancelUrl -Method Post -Headers $partnerHeaders).status
(Invoke-RestMethod $cancelUrl -Method Post -Headers $partnerHeaders).status
~~~

## API behavior

- `GET /room-types` lists active room types. `GET /availability` returns the smallest unreserved capacity across the stay. Both are public. Check-in is inclusive and check-out is exclusive. Stays must be 1–30 nights. Unknown room types or missing nightly inventory return HTTP 404, and invalid inputs return HTTP 422.
- `POST /booking-requests` takes `room_type_id`, `check_in`, `check_out`, and a positive integer `quantity`. It requires a nonblank `Idempotency-Key` of up to 255 characters. A new request returns HTTP 202, an identical retry returns HTTP 200, and a reused key with different details returns HTTP 409. A new booking with check-in before today's date in the hotel's timezone returns HTTP 422. Same-day check-in is allowed. If check-in has passed by the time the worker processes a pending request, it records `CHECK_IN_PASSED` without changing inventory.
- `GET /booking-requests/{request_id}` returns `PENDING`, `CONFIRMED`, `REJECTED`, or `NEEDS_REVIEW`. A rejected request has a reason such as `INSUFFICIENT_INVENTORY` and a null reservation ID. `GET /reservations/{reservation_id}` returns dates, quantity, status, and creation time for a confirmed or cancelled reservation.
- `POST /reservations/{reservation_id}/cancel` takes no body. The first cancellation must occur before midnight at the start of check-in day in `HOTEL_TIMEZONE`. A first cancellation after the cutoff or a cancellation with inconsistent inventory returns HTTP 409. Repeating a successful cancellation returns HTTP 200, even after the cutoff. The original booking request remains `CONFIRMED`.
- Booking and reservation routes require a partner bearer credential. Missing or invalid credentials return HTTP 401. A valid partner receives HTTP 404 for unknown records and records owned by another partner.

## Transactions, idempotency, and the outbox

1. **Intake.** The API inserts a `PENDING` request and its `booking.requested` event together. The database enforces uniqueness on the partner and idempotency key. An identical retry uses the existing request and its current status. If intake fails before commit, the request and event roll back together.
2. **Publication.** The publisher locks a pending booking and its intake event with `FOR UPDATE SKIP LOCKED`. It retries an event that has never published after ten seconds. If a published event has gone five minutes without an attempt and its booking is still pending, the publisher sends it again with the same stored event ID. The publisher makes at most five recorded send attempts. When the final attempt's waiting period expires, the publisher moves a still-pending booking to `NEEDS_REVIEW`. An accepted send followed by a database rollback can still produce duplicate deliveries.
3. **Processing.** The worker locks the booking request and then the nightly inventory rows in date order. A confirmation updates inventory, creates the reservation, and saves `booking.confirmed` in the same transaction. A rejection saves the reason and `booking.rejected` together. The worker acknowledges SQS after commit. A duplicate delivery returns the existing request outcome, so it can be acknowledged without reserving more rooms or adding an event.
4. **Cancellation.** The API locks the reservation and affected inventory rows. It releases inventory, marks the reservation `CANCELLED`, and saves `booking.cancelled` in one transaction. A unique index permits one event per outcome type and request. Each outcome has a stored event ID, type, and timestamp. Its payload carries the booking request and partner IDs, and the reservation ID when one exists.

## Logs and operational checks

The API and booking worker emit one JSON object per application log entry. The API generates an `X-Request-ID` for each HTTP call and returns it in the response. A new booking carries that ID in its queued event, so the original intake and worker deliveries share the same `request_id`. The API logs the route template and response status. A matching API retry sets `replayed`. The worker logs the `booking_request_id`, the consumed outbox `event_id`, and SQS's approximate `receive_count`. Older queue messages can be traced by booking and event IDs. Logs omit credentials, idempotency keys, receipt handles, and raw exception messages.

Example logs for a successful booking, from intake through confirmation:

```jsonl
{"timestamp":"2026-12-05T10:00:00.241+00:00","level":"INFO","logger":"hotel_booking.api","event":"api.request.completed","request_id":"b6f1dc2ab05747c6b5e991a3f6125123","method":"POST","booking_request_id":42,"booking_status":"PENDING","event_id":17,"route":"/booking-requests","status_code":202}
{"timestamp":"2026-12-05T10:00:01.174+00:00","level":"INFO","logger":"hotel_booking.worker","event":"booking.processing.completed","sqs_message_id":"message-1","receive_count":1,"request_id":"b6f1dc2ab05747c6b5e991a3f6125123","booking_request_id":42,"event_id":17,"booking_status":"CONFIRMED","reservation_id":38}
```

Example logs for a temporary database failure and the next SQS delivery:

```jsonl
{"timestamp":"2026-12-05T10:05:00.090+00:00","level":"WARNING","logger":"hotel_booking.worker","event":"booking.processing.failed","sqs_message_id":"message-2","receive_count":1,"request_id":"c513c6e476a948928a043301cd85711a","booking_request_id":43,"event_id":19,"error_type":"OperationalError"}
{"timestamp":"2026-12-05T10:06:00.108+00:00","level":"INFO","logger":"hotel_booking.worker","event":"booking.processing.retry","sqs_message_id":"message-2","receive_count":2,"request_id":"c513c6e476a948928a043301cd85711a","booking_request_id":43,"event_id":19}
```

Use `GET /health` for API liveness and `GET /health/database` for database readiness. Readiness runs `SELECT 1` and returns HTTP 503 when the API cannot query PostgreSQL. It checks connectivity independently of queue processing.

Run this read-only query against the database shared by the API and worker to check the pending backlog:

```sql
SELECT count(*) AS pending_requests,
       now() - min(created_at) AS oldest_pending_age
FROM booking_requests
WHERE status = 'PENDING';
```

An empty backlog returns zero requests and a null oldest age. A rising count and increasing oldest age suggest that intake is outpacing completed processing. Check the publisher and worker logs to locate the delay.

## Recover bookings that need review

Migration `0008_backfill_pending_bookings` creates missing intake events for legacy pending requests. The publisher can send them normally after upgrade.

If publication attempts are exhausted, the publisher logs the request and event IDs and moves the request to `NEEDS_REVIEW`. Use `python -m app.booking_recovery inspect <request-id>` to check the stored `booking.requested` event and its attempt history. After correcting the cause, run `python -m app.booking_recovery replay <request-id> <event-id>`. This works when the original queue message is gone.

### Recover requests from a dead-letter queue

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

Inspect `published_at`, `attempt_count`, and `last_error` to distinguish delivery failures from a published event with no completed booking.

## Run the tests

Use a dedicated PostgreSQL test database. The suite creates data, opens concurrent transactions, and creates and drops an isolated schema in that database. The test database role needs schema creation privileges. With the Compose database running and the example role `hotel`, create `hotel_test` once. Substitute your configured role if you changed it.

~~~powershell
docker compose exec db createdb -U hotel hotel_test
$env:TEST_DATABASE_URL = "postgresql+psycopg://hotel:YOUR_URL_ENCODED_PASSWORD@127.0.0.1:5433/hotel_test"
$previousDatabaseUrl = $env:DATABASE_URL
try {
    $env:DATABASE_URL = $env:TEST_DATABASE_URL
    python -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw "Test database migration failed." }
} finally {
    $env:DATABASE_URL = $previousDatabaseUrl
}
python -m pytest -q
~~~

Without `TEST_DATABASE_URL`, pytest skips PostgreSQL tests. Queue tests stub SQS with Botocore, so the full suite requires neither a running queue nor AWS credentials. Tests create their own room and inventory rows.

Run the booking concurrency tests or just the 100-request overbooking test independently.

~~~powershell
python -m pytest -v tests/test_booking_operation.py -k "concurrent or simultaneous or competing"
python -m pytest -v tests/test_booking_operation.py -k test_concurrent_booking_prevents_overbooking
~~~

The overbooking test contends for five rooms over the same two nights. It expects five confirmations, 95 inventory rejections, five reservations, and a reserved count of five for each night.

## Stop local services

Press **Ctrl+C** in the worker, publisher, and API terminals. Let the worker finish any in-flight transaction before stopping the queue or PostgreSQL. Incomplete deliveries become available again after their visibility timeout if the queue is still running.

~~~powershell
docker stop hotel-booking-sqs
docker compose stop db
~~~

The demo queue is in memory, so stopping its `--rm` container removes the queue and queued messages. Keep it up for worker-restart demos. After restarting ElasticMQ, recreate the queue and submit a new booking for the demo. `docker compose stop db` keeps the stopped database container and the `postgres_data` volume. `docker compose down` also removes the Compose container and network, while keeping the named volume for the next start.

**Intentional data reset only.** `docker compose down --volumes` deletes `postgres_data`, including bookings, inventory, and any test database in that volume. See [Docker Compose down](https://docs.docker.com/reference/cli/docker/compose/down/).

## Verification

- **Verified on Windows.** Fresh Python 3.13 virtual environment, PowerShell activation, dependency installation, migration upgrade and revision check, both seeds, partner provisioning, database readiness, API requests, a backlog query, and the full test suite (107 passed, including the 100-request overbooking test).
- **Observed outage and recovery.** Temporary PostgreSQL 18 and the [standalone ElasticMQ 1.6.15 release](https://github.com/softwaremill/elasticmq/releases/tag/v1.6.15) hosted the real API, publisher, and worker. With the worker process stopped, booking 2 returned HTTP 202 and stayed `PENDING` after publication. A retry returned HTTP 200 for booking 2. After restart it became `CONFIRMED` with reservation 2. Repeated cancellation produced one cancellation event. The test stopped the worker process directly and shortened queue visibility to exercise redelivery quickly.
- **Unverified here.** Docker Desktop and Compose startup, container stop and volume behavior, PostgreSQL 16 in Docker, the interactive Ctrl+C shutdown, and real AWS SQS/DLQ operations. The development database and its persistent volume were left untouched.
