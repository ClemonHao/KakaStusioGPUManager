"""Celery transport; PostgreSQL owns job state, not Celery's transient result backend."""
import time

from celery import Celery
from sqlalchemy import select

from .config import Settings
from .models import QueueMessage


def make_celery(settings: Settings):
    application = Celery("ai_executor", broker=settings.broker_url)
    application.conf.update(
        task_default_queue="execution.steps", task_serializer="json", accept_content=["json"],
        result_serializer="json", task_ignore_result=True, task_acks_late=True,
        task_reject_on_worker_lost=True, worker_prefetch_multiplier=1,
        task_default_delivery_mode="persistent", broker_connection_retry_on_startup=True,
        broker_transport_options={"confirm_publish": True},
        task_publish_retry=False, task_soft_time_limit=30, task_time_limit=45,
    )
    return application


def publish_pending(service, celery):
    """Publish then commit. A crash in between causes safe duplicate delivery."""
    count = 0
    with service.sessions.begin() as session:
        rows = session.scalars(select(QueueMessage).where(
            QueueMessage.published_at.is_(None), QueueMessage.available_at <= time.time()
        ).order_by(QueueMessage.available_at).limit(100).with_for_update(skip_locked=True)).all()
        for row in rows:
            celery.send_task("executor.step", args=[row.job_id, row.version],
                             task_id=row.id, queue="execution.steps", retry=False)
            row.published_at = time.time()
            count += 1
    return count
