from .config import Settings
from .db import check_schema
from .queue import make_celery
from .service import Service
from celery.signals import worker_process_init

settings = Settings.load()
service = Service(settings)
check_schema(service.engine)
celery_app = make_celery(settings)


@worker_process_init.connect
def reset_pool_after_fork(**kwargs):
    # PostgreSQL connections must never be shared by prefork child processes.
    service.engine.dispose(close=False)


@celery_app.task(name="executor.step")
def step(job_id: str, version: int):
    service.process(job_id, version)
