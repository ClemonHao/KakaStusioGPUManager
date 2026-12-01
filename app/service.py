from __future__ import annotations

import hashlib
import time
import uuid

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from .config import Settings
from .db import connect
from .executors import MockExecutor
from .models import Artifact, Attempt, Delivery, Event, Job, QueueMessage
from .schemas import JobCreate
from .storage import LocalStorage, StorageConflict, canonical_json, reserve_artifact

TERMINAL = {"succeeded", "failed", "cancelled"}


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


class Service:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.engine, self.sessions = connect(settings.database_url)
        self.storage = LocalStorage(settings.storage_root)
        self.executor = MockExecutor()

    def event(self, session, job, event_type: str):
        job.event_sequence += 1
        session.flush()
        artifacts = [artifact_dict(a) for a in session.scalars(select(Artifact).where(Artifact.job_id == job.id, Artifact.status == "ready"))]
        event = Event(id=str(uuid.uuid4()), job_id=job.id, client_id=job.client_id,
                      sequence=job.event_sequence, type=event_type, created_at=time.time(),
                      payload={"status": job.status, "attempt": job.attempt,
                               "error_code": job.error_code, "metadata": job.request["metadata"], "artifacts": artifacts})
        session.add(event)
        client = next(c for c in self.settings.clients if c.id == job.client_id)
        if client.webhook_url:
            session.flush()
            session.add(Delivery(event_id=event.id, client_id=job.client_id,
                                 status="pending", attempts=0, available_at=time.time(), lease_until=0))

    def schedule(self, session, job, *, delay=0, increment=True):
        if increment:
            job.dispatch_version += 1
        job.lease_token, job.lease_until = None, 0
        job.next_run_at = time.time() + delay
        job.updated_at = time.time()
        session.add(QueueMessage(id=str(uuid.uuid4()), job_id=job.id, version=job.dispatch_version,
                                 available_at=job.next_run_at))

    def create(self, client_id: str, data: JobCreate) -> dict:
        request = data.model_dump(exclude={"idempotency_key"})
        fingerprint = hashlib.sha256(canonical_json(request)).hexdigest()
        try:
            with self.sessions.begin() as session:
                existing = session.scalar(select(Job).where(Job.client_id == client_id, Job.idempotency_key == data.idempotency_key))
                if existing:
                    if existing.request_hash != fingerprint:
                        raise Conflict("Idempotency key already used with different content")
                    return job_dict(existing)
                stamp = time.time()
                job = Job(id=str(uuid.uuid4()), client_id=client_id, actor_id=data.actor_id,
                          idempotency_key=data.idempotency_key, request_hash=fingerprint,
                          request=request, status="queued", attempt=1, dispatch_version=1,
                          next_run_at=stamp, lease_until=0, event_sequence=0,
                          created_at=stamp, updated_at=stamp)
                session.add(job)
                session.flush()
                session.add(Attempt(id=str(uuid.uuid4()), job_id=job.id, number=1, status="queued", created_at=stamp))
                self.schedule(session, job, increment=False)
                self.event(session, job, "job.queued")
                return job_dict(job)
        except IntegrityError:
            # Concurrent requests with the same key race on the DB constraint.
            with self.sessions() as session:
                existing = session.scalar(select(Job).where(Job.client_id == client_id, Job.idempotency_key == data.idempotency_key))
                if not existing:
                    raise
                if existing.request_hash != fingerprint:
                    raise Conflict("Idempotency key already used with different content")
                return job_dict(existing)

    def require(self, session, client_id, job_id, *, lock=False):
        query = select(Job).where(Job.id == job_id, Job.client_id == client_id)
        job = session.scalar(query.with_for_update() if lock else query)
        if not job:
            raise NotFound("Job not found")
        return job

    def get(self, client_id, job_id):
        with self.sessions() as session:
            job = self.require(session, client_id, job_id)
            result = job_dict(job)
            result["artifacts"] = [artifact_dict(a) for a in session.scalars(select(Artifact).where(Artifact.job_id == job.id, Artifact.status == "ready"))]
            return result

    def cancel(self, client_id, job_id):
        with self.sessions.begin() as session:
            job = self.require(session, client_id, job_id, lock=True)
            if job.status in TERMINAL:
                return job_dict(job)
            job.status, job.updated_at = "cancelled", time.time()
            job.dispatch_version += 1
            job.lease_token, job.lease_until = None, 0
            attempt = session.scalar(select(Attempt).where(Attempt.job_id == job.id, Attempt.number == job.attempt))
            attempt.status = "cancelled"
            self.event(session, job, "job.cancelled")
            return job_dict(job)

    def retry(self, client_id, job_id):
        with self.sessions.begin() as session:
            job = self.require(session, client_id, job_id, lock=True)
            if job.status != "failed":
                raise Conflict("Only failed jobs can be retried")
            if job.attempt >= self.settings.max_attempts:
                raise Conflict("Maximum attempts reached")
            job.attempt += 1
            job.status, job.error_code = "queued", None
            job.executor_ref, job.ready_at = None, None
            session.add(Attempt(id=str(uuid.uuid4()), job_id=job.id, number=job.attempt,
                                status="queued", created_at=time.time()))
            self.schedule(session, job)
            self.event(session, job, "job.queued")
            return job_dict(job)

    def process(self, job_id: str, version: int):
        """One short durable step. Broker redelivery is safe; no GPU-length ACK hold."""
        if self.settings.backend != "mock":
            raise RuntimeError("Real ComfyUI executor is not implemented")
        token, stamp = str(uuid.uuid4()), time.time()
        with self.sessions.begin() as session:
            claimed = session.execute(update(Job).where(
                Job.id == job_id, Job.dispatch_version == version, Job.status.not_in(TERMINAL),
                Job.lease_until < stamp, Job.next_run_at <= stamp,
            ).values(lease_token=token, lease_until=stamp + self.settings.lease_seconds))
            if claimed.rowcount != 1:
                return False
        # Persisted lease survives a killed worker. Row lock fences cancellation/recovery.
        with self.sessions.begin() as session:
            job = session.scalar(select(Job).where(Job.id == job_id, Job.lease_token == token).with_for_update())
            if not job or job.dispatch_version != version or job.status in TERMINAL:
                return False
            attempt = session.scalar(select(Attempt).where(Attempt.job_id == job.id, Attempt.number == job.attempt))
            inputs = job.request["inputs"]
            if job.status == "queued":
                job.executor_ref = self.executor.submit(job_id=job.id, attempt=job.attempt, inputs=inputs)
                job.ready_at = time.time() + inputs["duration_seconds"]
                job.status, attempt.status = "running", "running"
                self.event(session, job, "job.running")
                self.schedule(session, job, delay=min(inputs["duration_seconds"], self.settings.poll_seconds))
            elif job.status == "running":
                if time.time() < job.ready_at:
                    self.schedule(session, job, delay=self.settings.poll_seconds)
                elif inputs["scenario"] == "fail_always" or (inputs["scenario"] == "fail_once" and job.attempt == 1):
                    self.fail(session, job, attempt, "mock_execution_failed")
                else:
                    # Commit key reservation BEFORE writing a file in the next step.
                    reserve_artifact(session, client_id=job.client_id, job_id=job.id,
                                     attempt_id=attempt.id, original_name=inputs["original_name"], actor_id=job.actor_id)
                    job.status, attempt.status = "collecting", "collecting"
                    self.event(session, job, "job.collecting")
                    self.schedule(session, job)
            elif job.status == "collecting":
                artifact = session.scalar(select(Artifact).where(Artifact.job_id == job.id, Artifact.attempt_id == attempt.id, Artifact.output_slot == "result"))
                body = canonical_json(self.executor.result(reference=job.executor_ref, inputs=inputs))
                if len(body) > self.settings.max_result_bytes:
                    artifact.status = "failed"
                    self.fail(session, job, attempt, "result_too_large")
                else:
                    try:
                        checksum, size = self.storage.put_once(artifact.storage_key, body)
                    except StorageConflict:
                        artifact.status = "failed"
                        self.fail(session, job, attempt, "artifact_conflict")
                    except OSError:
                        # Preserve reservation and stage: recovery retries collection only.
                        job.error_code = "storage_temporarily_unavailable"
                        self.schedule(session, job, delay=5)
                    else:
                        artifact.status, artifact.content_sha256, artifact.size_bytes = "ready", checksum, size
                        job.status, attempt.status, job.error_code = "succeeded", "succeeded", None
                        job.updated_at = time.time()
                        job.lease_token, job.lease_until = None, 0
                        self.event(session, job, "job.succeeded")
            else:
                self.fail(session, job, attempt, "unknown_execution_stage")
        return True

    def fail(self, session, job, attempt, code):
        job.status, attempt.status = "failed", "failed"
        job.error_code = attempt.error_code = code
        job.updated_at = time.time()
        job.lease_token, job.lease_until = None, 0
        self.event(session, job, "job.failed")

    def recover(self):
        """Re-schedule abandoned short steps; mock submission has deterministic identity."""
        stamp = time.time()
        with self.sessions.begin() as session:
            jobs = session.scalars(select(Job).where(Job.status.not_in(TERMINAL), Job.lease_until > 0, Job.lease_until < stamp).with_for_update(skip_locked=True)).all()
            for job in jobs:
                self.schedule(session, job)
            # Recover a lost broker message as well (publish confirmed != consumed).
            stale = session.scalars(select(Job).where(Job.status.not_in(TERMINAL), Job.lease_until == 0,
                Job.next_run_at < stamp - self.settings.lease_seconds).with_for_update(skip_locked=True)).all()
            for job in stale:
                self.schedule(session, job)
        return len(jobs) + len(stale)

    def tick_inline(self, client_id: str | None = None) -> int:
        """Development/test transport; uses the same durable steps without RabbitMQ."""
        if client_id is None:
            self.recover()
        with self.sessions() as session:
            query = select(QueueMessage).join(Job, Job.id == QueueMessage.job_id).where(
                QueueMessage.published_at.is_(None), QueueMessage.available_at <= time.time())
            if client_id is not None:
                query = query.where(Job.client_id == client_id)
            rows = [(m.id, m.job_id, m.version) for m in session.scalars(query.order_by(QueueMessage.available_at).limit(100))]
        for message_id, job_id, version in rows:
            self.process(job_id, version)
            with self.sessions.begin() as session:
                session.execute(update(QueueMessage).where(QueueMessage.id == message_id).values(published_at=time.time()))
        return len(rows)


def job_dict(job):
    return {"id": job.id, "client_id": job.client_id, "actor_id": job.actor_id, "status": job.status,
            "attempt": job.attempt, "workflow": job.request["workflow"], "metadata": job.request["metadata"],
            "error_code": job.error_code, "created_at": job.created_at, "updated_at": job.updated_at}


def artifact_dict(artifact):
    return {"id": artifact.id, "job_id": artifact.job_id, "attempt_id": artifact.attempt_id,
            "original_name": artifact.original_name, "created_at": artifact.created_at,
            "storage_backend": artifact.storage_backend, "storage_key": artifact.storage_key,
            "content_sha256": artifact.content_sha256, "size_bytes": artifact.size_bytes,
            "media_type": artifact.media_type, "status": artifact.status,
            "download_url": f"/v1/artifacts/{artifact.id}/content"}
