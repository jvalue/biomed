from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from crawler_common.harvest.queue import RabbitWorker


@pytest.mark.parametrize(
    "payload", [b"[]", b"null", b"1", b'"string"', b"\xff", b"{}", b"{broken"]
)
def test_malformed_message_is_rejected_without_restarting_worker(monkeypatch, payload):
    connection = MagicMock()
    channel = connection.channel.return_value
    channel.basic_get.return_value = (SimpleNamespace(delivery_tag=17), None, payload)
    monkeypatch.setattr(
        "crawler_common.harvest.queue.pika.BlockingConnection", lambda _: connection
    )
    service = MagicMock()
    with RabbitWorker(service, "amqp://guest:guest@localhost/", "test") as worker:
        assert worker.work(once=True) == 0

    channel.basic_nack.assert_called_once_with(17, requeue=False)
    channel.basic_ack.assert_not_called()
    service.process_job.assert_not_called()
