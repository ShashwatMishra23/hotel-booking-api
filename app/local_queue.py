"""In-memory queue for the loopback demo's publisher and worker."""

from dataclasses import dataclass
from threading import Condition
from time import monotonic
from uuid import uuid4


@dataclass
class Message:
    body: str
    visible_at: float
    receipt: str = ""
    receives: int = 0


class LocalQueue:
    def __init__(self) -> None:
        self.ready = Condition()
        self.messages: dict[str, Message] = {}
        self.closed = False

    def send_message(self, *, QueueUrl: str, MessageBody: str) -> dict:
        message_id = uuid4().hex
        with self.ready:
            self.messages[message_id] = Message(MessageBody, monotonic())
            self.ready.notify()
        return {"MessageId": message_id}

    def receive_message(
        self, *, QueueUrl: str, MaxNumberOfMessages: int, MessageSystemAttributeNames: list[str],
        WaitTimeSeconds: int, VisibilityTimeout: int,
    ) -> dict:
        deadline = monotonic() + WaitTimeSeconds
        with self.ready:
            while not self.closed:
                now = monotonic()
                wake = deadline
                for message_id, message in self.messages.items():
                    if message.visible_at <= now:
                        message.visible_at = now + VisibilityTimeout
                        message.receipt = uuid4().hex
                        message.receives += 1
                        return {"Messages": [{
                            "MessageId": message_id,
                            "ReceiptHandle": message.receipt,
                            "Body": message.body,
                            "Attributes": {"ApproximateReceiveCount": str(message.receives)},
                        }]}
                    wake = min(wake, message.visible_at)
                if wake <= now:
                    break
                self.ready.wait(wake - now)
        return {}

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> dict:
        with self.ready:
            key = next((key for key, message in self.messages.items() if message.receipt == ReceiptHandle), None)
            if key is not None:
                del self.messages[key]
        return {}

    def close(self) -> None:
        with self.ready:
            self.closed = True
            self.ready.notify_all()
