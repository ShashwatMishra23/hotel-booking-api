from os import getenv

import boto3
from botocore.config import Config


def get_queue_url() -> str:
    queue_url = getenv("SQS_QUEUE_URL", "").strip()
    if not queue_url:
        raise SystemExit("Set SQS_QUEUE_URL to the standard SQS queue URL.")
    return queue_url


def create_sqs_client(*, read_timeout: int):
    return boto3.client(
        "sqs",
        region_name=getenv("AWS_REGION") or None,
        config=Config(connect_timeout=3, read_timeout=read_timeout, retries={"total_max_attempts": 1}),
    )
