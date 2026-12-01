import hashlib
import time

import pytest
from sqlalchemy import select

from app.models import Artifact, Attempt, Job, QueueMessage
from app.schemas import JobCreate
from app.service import Conflict, Service


def create(service, payload):
    return service.create("kaka-studio", JobCreate.model_validate(payload))


def finish(service):
    for _ in range(4):
        service.tick_inline()


def test_full_pipeline_and_checksum(service, payload):
    job = create(service, payload)
    finish(service)
    result = service.get("kaka-studio", job["id"])
    assert result["status"] == "succeeded"
    artifact = result["artifacts"][0]
    content = service.storage.path(artifact["storage_key"]).read_bytes()
    assert hashlib.sha256(content).hexdigest() == artifact["content_sha256"]
    assert b'"mock":true' in content
    assert artifact["media_type"] == "application/json"


def test_idempotency_and_conflict(service, payload):
    first = create(service, payload)
    assert create(service, payload)["id"] == first["id"]
    payload["inputs"]["prompt"] = "changed"
    with pytest.raises(Conflict):
        create(service, payload)


def test_duplicate_delivery_does_not_execute_twice(service, payload):
    job = create(service, payload)
    assert service.process(job["id"], 1)
    assert not service.process(job["id"], 1)
    finish(service)
    with service.sessions() as session:
        assert len(session.scalars(select(Artifact)).all()) == 1
        assert len(session.scalars(select(Attempt)).all()) == 1


def test_failure_retry_has_distinct_attempt(service, payload):
    payload["inputs"]["scenario"] = "fail_once"
    job = create(service, payload)
    finish(service)
    assert service.get("kaka-studio", job["id"])["status"] == "failed"
    assert service.retry("kaka-studio", job["id"])["attempt"] == 2
    finish(service)
    assert service.get("kaka-studio", job["id"])["status"] == "succeeded"
    with service.sessions() as session:
        assert [a.status for a in session.scalars(select(Attempt).order_by(Attempt.number))] == ["failed", "succeeded"]


def test_retry_budget(service, payload):
    payload["inputs"]["scenario"] = "fail_always"
    job = create(service, payload)
    for number in range(1, 4):
        finish(service)
        assert service.get("kaka-studio", job["id"])["status"] == "failed"
        if number < 3:
            service.retry("kaka-studio", job["id"])
    with pytest.raises(Conflict):
        service.retry("kaka-studio", job["id"])


@pytest.mark.parametrize("ticks", [0, 1, 2])
def test_cancel_fences_queued_messages(service, payload, ticks):
    job = create(service, payload)
    for _ in range(ticks):
        service.tick_inline()
    service.cancel("kaka-studio", job["id"])
    finish(service)
    result = service.get("kaka-studio", job["id"])
    assert result["status"] == "cancelled"
    assert result["artifacts"] == []


def test_worker_restart_keeps_reference_and_reservation(service, payload):
    job = create(service, payload)
    service.tick_inline()
    service.tick_inline()
    with service.sessions() as session:
        key = session.scalar(select(Artifact)).storage_key
        reference = session.get(Job, job["id"]).executor_ref
    restarted = Service(service.settings)
    finish(restarted)
    assert restarted.get("kaka-studio", job["id"])["artifacts"][0]["storage_key"] == key
    with restarted.sessions() as session:
        assert session.get(Job, job["id"]).executor_ref == reference
    restarted.engine.dispose()


def test_crash_after_file_write_reuses_reserved_key(service, payload, monkeypatch):
    job = create(service, payload)
    service.tick_inline()
    service.tick_inline()
    write = service.storage.put_once

    def crash_after_write(key, content):
        write(key, content)
        raise OSError("simulated disk response failure")

    monkeypatch.setattr(service.storage, "put_once", crash_after_write)
    service.tick_inline()
    with service.sessions.begin() as session:
        artifact = session.scalar(select(Artifact))
        key = artifact.storage_key
        assert artifact.status == "pending"
        job_row = session.get(Job, job["id"])
        assert job_row.status == "collecting"
        job_row.next_run_at = 0
        for message in session.scalars(select(QueueMessage).where(QueueMessage.published_at.is_(None))):
            message.available_at = 0
    monkeypatch.setattr(service.storage, "put_once", write)
    finish(service)
    assert service.get("kaka-studio", job["id"])["artifacts"][0]["storage_key"] == key


def test_expired_lease_is_recovered(service, payload):
    job = create(service, payload)
    with service.sessions.begin() as session:
        row = session.get(Job, job["id"])
        row.lease_token, row.lease_until = "dead-worker", time.time() - 1
    assert service.recover() == 1
    finish(service)
    assert service.get("kaka-studio", job["id"])["status"] == "succeeded"


def test_lost_broker_message_is_rescheduled(service, payload):
    job = create(service, payload)
    with service.sessions.begin() as session:
        session.get(Job, job["id"]).next_run_at = time.time() - 100
        session.scalar(select(QueueMessage)).published_at = time.time() - 100
    assert service.recover() == 1
    finish(service)
    assert service.get("kaka-studio", job["id"])["status"] == "succeeded"
