"""Initialize or serve the local Docker Compose booking demo."""

import argparse
import os
from contextlib import closing
from time import monotonic, sleep

import uvicorn
from alembic import command
from alembic.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.demo_seed import seed_console
from app.sqs import create_sqs_client, get_queue_url


def initialize() -> None:
    command.upgrade(Config("alembic.ini"), "head")
    seed_console()
    queue_url = get_queue_url()
    deadline = monotonic() + 45
    with closing(create_sqs_client(read_timeout=2)) as queue:
        while True:
            try:
                queue.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])
                return
            except (BotoCoreError, ClientError):
                if monotonic() >= deadline:
                    raise SystemExit("The local booking queue did not become ready.") from None
                sleep(1)


def serve() -> None:
    from app.main import app

    port = int(os.getenv("BOOKING_HTTP_PORT", "8081"))
    if not 1 <= port <= 65535:
        raise SystemExit("BOOKING_HTTP_PORT must be between 1 and 65535.")
    app.state.console_origin = f"http://127.0.0.1:{port}"
    # Docker's loopback port mapping can present a bridge address to the container.
    app.state.console_through_docker = True
    uvicorn.run(app, host="0.0.0.0", port=8000, proxy_headers=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("init", "api"))
    if parser.parse_args().mode == "init":
        initialize()
    else:
        serve()
