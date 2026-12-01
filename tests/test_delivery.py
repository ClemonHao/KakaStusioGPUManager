import hashlib
import hmac
import time

import httpx
import pytest
from sqlalchemy import select

from app.models import Delivery, QueueMessage
from app.notifications import deliver_one
from app.queue import publish_pending
from app.schemas import JobCreate


def test_publish_failure_preserves_outbox(service, payload):
    service.create("kaka-studio", JobCreate.model_validate(payload))

    class Broker:
        def send_task(self, *args, **kwargs):
            raise ConnectionError("broker offline")

    with pytest.raises(ConnectionError):
        publish_pending(service, Broker())
    with service.sessions() as session:
        assert session.scalar(select(QueueMessage)).published_at is None


def test_publisher_confirms_and_persistence(service, payload):
    from app.queue import make_celery
    celery = make_celery(service.settings)
    assert celery.conf.broker_transport_options["confirm_publish"]
    assert celery.conf.task_acks_late
    assert celery.conf.worker_prefetch_multiplier == 1
    service.create("kaka-studio", JobCreate.model_validate(payload))
    sent = []

    class Broker:
        def send_task(self, *args, **kwargs):
            sent.append((args, kwargs))

    assert publish_pending(service, Broker()) == 1
    assert publish_pending(service, Broker()) == 0
    assert len(sent) == 1


def test_signed_webhook_retry_and_event_identity(service, payload, tmp_path):
    secret = tmp_path / "webhook-secret"
    secret.write_text("c" * 64)
    client = service.settings.clients[0]
    client.webhook_url = "https://portal.example/internal/events"
    client.webhook_secret_file = secret
    service.create("kaka-studio", JobCreate.model_validate(payload))
    seen = []

    def handler(request):
        timestamp = request.headers["X-Webhook-Timestamp"]
        expected = hmac.new(b"c" * 64, timestamp.encode() + b"." + request.content, hashlib.sha256).hexdigest()
        assert request.headers["X-Webhook-Signature"] == "sha256=" + expected
        seen.append(request.headers["X-Event-ID"])
        return httpx.Response(503 if len(seen) == 1 else 204)

    with httpx.Client(transport=httpx.MockTransport(handler)) as transport:
        assert deliver_one(service, transport)
        with service.sessions.begin() as session:
            row = session.scalar(select(Delivery))
            assert row.status == "pending"
            row.available_at = 0
        assert deliver_one(service, transport)
    assert seen[0] == seen[1]
    with service.sessions() as session:
        row = session.scalar(select(Delivery))
        assert row.status == "sent"
        assert row.attempts == 2


def test_expired_notification_lease_is_replayed(service, payload, tmp_path):
    secret = tmp_path / "webhook-secret"
    secret.write_text("c" * 64)
    service.settings.clients[0].webhook_url = "https://portal.example/events"
    service.settings.clients[0].webhook_secret_file = secret
    service.create("kaka-studio", JobCreate.model_validate(payload))
    with service.sessions.begin() as session:
        row = session.scalar(select(Delivery))
        row.status, row.lease_until, row.lease_token = "sending", time.time() - 1, "dead-sender"
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(204))) as transport:
        assert deliver_one(service, transport)
    with service.sessions() as session:
        assert session.scalar(select(Delivery)).status == "sent"
