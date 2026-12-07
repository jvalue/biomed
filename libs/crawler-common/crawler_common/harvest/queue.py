"""RabbitMQ publisher and single-concurrency durable worker."""

from __future__ import annotations

import json
import logging
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Self

import pika

from .service import HarvestService

logger = logging.getLogger(__name__)


class RabbitPublisher:
    def __init__(self, url: str, queue_name: str) -> None:
        self.url = url
        self.queue_name = queue_name
        self.connection = None
        self.channel = None
        self._connect()

    def _connect(self) -> None:
        if self.connection is not None and self.connection.is_open:
            return
        parameters = pika.URLParameters(self.url)
        parameters.heartbeat = 60
        parameters.blocked_connection_timeout = 120
        self.connection = pika.BlockingConnection(parameters)
        self.channel = self.connection.channel()
        self.channel.queue_declare(queue=self.queue_name, durable=True)
        self.channel.confirm_delivery()

    def publish(self, message: dict[str, object], *, message_id: str) -> None:
        self._connect()
        try:
            confirmed = self.channel.basic_publish(
                exchange="",
                routing_key=self.queue_name,
                body=json.dumps(message, separators=(",", ":")).encode(),
                properties=pika.BasicProperties(
                    delivery_mode=2,
                    content_type="application/json",
                    message_id=message_id,
                    type="harvest-download.v1",
                ),
                mandatory=True,
            )
        except pika.exceptions.AMQPError:
            self._drop_connection()
            raise
        if confirmed is False:
            raise RuntimeError("RabbitMQ did not confirm the publish")

    def tick(self) -> None:
        """Service heartbeats while the coordinator has nothing to publish."""

        self._connect()
        try:
            self.connection.process_data_events(time_limit=0)
        except pika.exceptions.AMQPError:
            self._drop_connection()
            self._connect()

    def _drop_connection(self) -> None:
        try:
            if self.connection is not None and self.connection.is_open:
                self.connection.close()
        except pika.exceptions.AMQPError:
            pass
        self.connection = None
        self.channel = None

    def close(self) -> None:
        if self.connection is not None and self.connection.is_open:
            self.connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class RabbitWorker:
    """A polling worker whose main thread keeps Pika heartbeats flowing."""

    def __init__(
        self,
        service: HarvestService,
        url: str,
        queue_name: str,
        worker_id: str | None = None,
    ) -> None:
        parameters = pika.URLParameters(url)
        parameters.heartbeat = 60
        parameters.blocked_connection_timeout = 120
        self.connection = pika.BlockingConnection(parameters)
        self.channel = self.connection.channel()
        self.queue_name = queue_name
        self.worker_id = worker_id or f"{socket.gethostname()}:{id(self)}"
        self.service = service
        self.channel.queue_declare(queue=queue_name, durable=True)
        self.channel.basic_qos(prefetch_count=1)

    def work(self, *, once: bool = False, idle_timeout: float | None = None) -> int:
        processed = 0
        idle_since = time.monotonic()
        with ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="harvest-download"
        ) as pool:
            while True:
                method, _properties, body = self.channel.basic_get(
                    self.queue_name, auto_ack=False
                )
                if method is None:
                    self.connection.process_data_events(time_limit=0.5)
                    if once or (
                        idle_timeout is not None
                        and time.monotonic() - idle_since >= idle_timeout
                    ):
                        return processed
                    continue
                idle_since = time.monotonic()
                try:
                    message = json.loads(body.decode("utf-8"))
                    if (
                        not isinstance(message, dict)
                        or message.get("schema") != 1
                        or not isinstance(message.get("job_id"), str)
                    ):
                        raise ValueError("invalid harvest-download.v1 message")
                    future = pool.submit(
                        self.service.process_job,
                        message["job_id"],
                        worker_id=self.worker_id,
                    )
                    lease_refresh_at = time.monotonic() + max(
                        1, self.service.config.lease_seconds / 3
                    )
                    while not future.done():
                        self.connection.process_data_events(time_limit=0.5)
                        if time.monotonic() >= lease_refresh_at:
                            self.service.refresh_job_lease(
                                message["job_id"], self.worker_id
                            )
                            lease_refresh_at = time.monotonic() + max(
                                1, self.service.config.lease_seconds / 3
                            )
                    future.result()
                    # Processing failures are durably scheduled in the DB. Acking
                    # avoids a hot broker redelivery loop; outbox owns the retry.
                    self.channel.basic_ack(method.delivery_tag)
                    processed += 1
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    logger.exception("discarding malformed harvest message")
                    self.channel.basic_nack(method.delivery_tag, requeue=False)
                except Exception:
                    logger.exception("worker infrastructure failed; requeueing message")
                    self.channel.basic_nack(method.delivery_tag, requeue=True)
                    raise
                if once:
                    return processed

    def close(self) -> None:
        if self.connection.is_open:
            self.connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
