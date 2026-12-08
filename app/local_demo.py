"""Run the booking console with a temporary, seeded PostgreSQL database."""

import argparse
import os
from datetime import timedelta
from pathlib import Path
from secrets import token_urlsafe
from shutil import which
from socket import socket
from subprocess import run
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread


def main() -> None:
    installed = which("pg_ctl")
    default_bin = Path(installed).parent if installed else Path(r"C:\\Program Files\\PostgreSQL\\18\\bin")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--postgres-bin", type=Path, default=default_bin)
    args = parser.parse_args()
    suffix = ".exe" if os.name == "nt" else ""
    initdb = args.postgres_bin / ("initdb" + suffix)
    pg_ctl = args.postgres_bin / ("pg_ctl" + suffix)
    if not initdb.is_file() or not pg_ctl.is_file():
        parser.error("PostgreSQL binaries were not found. Set --postgres-bin.")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535.")
    with socket() as listener:
        listener.bind(("127.0.0.1", 0))
        database_port = listener.getsockname()[1]

    with TemporaryDirectory(prefix="hotel-booking-console-") as scratch:
        folder = Path(scratch)
        data = folder / "data"
        password_file = folder / "password"
        password = token_urlsafe(24)
        password_file.write_text(password + "\n", encoding="ascii")
        run([
            str(initdb), "-D", str(data), "-U", "postgres", "-A", "scram-sha-256",
            f"--pwfile={password_file}", "-E", "UTF8", "--no-locale",
        ], check=True)
        password_file.unlink()
        with (data / "postgresql.conf").open("a", encoding="ascii") as config:
            config.write(f"\nlisten_addresses = '127.0.0.1'\nport = {database_port}\n")
        server = [str(pg_ctl), "-D", str(data)]
        run([*server, "-l", str(folder / "postgres.log"), "-w", "start"], check=True)
        try:
            os.environ["DATABASE_URL"] = f"postgresql+psycopg://postgres:{password}@127.0.0.1:{database_port}/postgres"
            run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
            run([sys.executable, "-m", "app.seed"], check=True)
            serve_console(args.port)
        finally:
            run([*server, "-w", "-m", "fast", "stop"], check=True)


def serve_console(port: int) -> None:
    import uvicorn

    from app.booking_service import hotel_today
    from app.booking_worker import poll_messages
    from app.console import DEMO_DAYS_AHEAD, DEMO_PARTNER_ID
    from app.database import get_session_factory
    from app.local_queue import LocalQueue
    from app.main import app
    from app.models import Partner
    from app.outbox_publisher import publish_events
    from app.seed_inventory import seed_inventory

    first_night = hotel_today()
    sessions = get_session_factory()
    with sessions.begin() as db:
        db.add(Partner(id=DEMO_PARTNER_ID))
        seed_inventory(db, first_night, first_night + timedelta(days=DEMO_DAYS_AHEAD), capacity=5)
    app.state.console_origin = f"http://127.0.0.1:{port}"
    stop = Event()
    queue = LocalQueue()
    queue_url = "local-booking-requests"
    publisher = Thread(target=publish_events, args=(sessions, queue, queue_url, stop), name="demo-publisher")
    worker = Thread(target=poll_messages, args=(sessions, queue, queue_url, 10, stop), name="demo-worker")
    publisher.start()
    worker.start()
    print(f"Booking Console: {app.state.console_origin}/demo (publisher and worker running)", flush=True)
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, proxy_headers=False)
    finally:
        stop.set()
        queue.close()
        publisher.join()
        worker.join()
        sessions.kw["bind"].dispose()


if __name__ == "__main__":
    main()
