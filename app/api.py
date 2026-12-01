from contextlib import asynccontextmanager
import hmac
import asyncio
import logging
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, text

from .config import Settings, read_secret
from .db import check_schema
from .models import Artifact, Delivery, Event
from .schemas import JobCreate
from .service import Conflict, NotFound, Service
from .gpus import GPUMonitorService


def create_app(settings: Settings | None = None):
    settings = settings or Settings.load()
    service = Service(settings)

    @asynccontextmanager
    async def lifespan(app):
        check_schema(service.engine)
        async def poll_gpus():
            while True:
                await asyncio.sleep(settings.gpu_monitor_poll_seconds)
                try:
                    await asyncio.to_thread(gpu_monitor.list)
                except Exception:
                    logging.getLogger(__name__).warning("GPU monitoring cycle failed")
        polling = asyncio.create_task(poll_gpus()) if settings.gpus else None
        try:
            yield
        finally:
            if polling:
                polling.cancel()
                try:
                    await polling
                except asyncio.CancelledError:
                    pass
            service.engine.dispose()

    app = FastAPI(title="Portable AI Executor", version="0.1.0", lifespan=lifespan)
    app.state.service = service
    gpu_monitor = GPUMonitorService(settings)
    app.state.gpu_monitor = gpu_monitor
    security = HTTPBearer(auto_error=False)

    def client(credentials: HTTPAuthorizationCredentials | None = Depends(security)):
        if credentials and credentials.scheme.lower() == "bearer":
            for candidate in settings.clients:
                if hmac.compare_digest(credentials.credentials.encode(), read_secret(candidate.token_file).encode()):
                    return candidate
        raise HTTPException(401, "Invalid service credential", headers={"WWW-Authenticate": "Bearer"})

    def require_mock():
        if not settings.mock_api_enabled or settings.backend != "mock":
            raise HTTPException(404, "Mock API is disabled")

    def gpu_reader(caller=Depends(client)):
        if not caller.gpu_monitor:
            raise HTTPException(403, "GPU monitoring permission required")
        return caller

    @app.get("/v1/gpus", dependencies=[Depends(gpu_reader)])
    def gpus(node_id: str | None = None, mode: Literal["shared", "comfyui"] | None = None):
        return {"items": gpu_monitor.list(node_id=node_id, mode=mode)}

    @app.get("/v1/gpus/{gpu_id}", dependencies=[Depends(gpu_reader)])
    def gpu(gpu_id: str):
        device = next((g for g in settings.gpus if g.id == gpu_id), None)
        if not device:
            raise HTTPException(404, "GPU not configured")
        return gpu_monitor.inspect(device)

    @app.exception_handler(Conflict)
    async def conflict(_, error):
        return JSONResponse(status_code=409, content={"detail": str(error)})

    @app.exception_handler(NotFound)
    async def not_found(_, error):
        return JSONResponse(status_code=404, content={"detail": str(error)})

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        try:
            check_schema(service.engine)
            with service.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            if settings.backend != "mock":
                raise RuntimeError("Executor is not configured")
        except Exception:
            return JSONResponse(status_code=503, content={"status": "not_ready"})
        # Accepted jobs survive broker outages via the transactional outbox.
        return {"status": "ready", "backend": settings.backend, "broker_required_for_acceptance": False}

    @app.get("/v1/workflows")
    def workflows(_=Depends(client)):
        return {"items": [{"id": "mock-v1", "version": "1", "mock": True,
                           "configured": settings.backend == "mock", "output_media_type": "application/json",
                           "input_schema": JobCreate.model_json_schema()}]}

    @app.post("/v1/jobs", status_code=202)
    def create(data: JobCreate, caller=Depends(client)):
        if settings.backend != "mock":
            raise HTTPException(503, "ComfyUI executor is not configured")
        return service.create(caller.id, data)

    @app.get("/v1/jobs/{job_id}")
    def get(job_id: str, caller=Depends(client)):
        return service.get(caller.id, job_id)

    @app.post("/v1/jobs/{job_id}/cancel")
    def cancel(job_id: str, caller=Depends(client)):
        return service.cancel(caller.id, job_id)

    @app.post("/v1/jobs/{job_id}/retry", status_code=202)
    def retry(job_id: str, caller=Depends(client)):
        return service.retry(caller.id, job_id)

    @app.get("/v1/jobs/{job_id}/events")
    def events(job_id: str, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500), caller=Depends(client)):
        with service.sessions() as session:
            service.require(session, caller.id, job_id)
            rows = session.scalars(select(Event).where(Event.job_id == job_id, Event.sequence > after).order_by(Event.sequence).limit(limit)).all()
            return {"items": [{"event_id": e.id, "sequence": e.sequence, "type": e.type,
                               "created_at": e.created_at, "data": e.payload} for e in rows],
                    "next_after": rows[-1].sequence if rows else after}

    @app.get("/v1/artifacts/{artifact_id}/content")
    def download(artifact_id: str, caller=Depends(client)):
        with service.sessions() as session:
            artifact = session.scalar(select(Artifact).where(Artifact.id == artifact_id, Artifact.client_id == caller.id, Artifact.status == "ready"))
            if not artifact:
                raise HTTPException(404, "Artifact not found")
            path = service.storage.path(artifact.storage_key)
            if not path.is_file():
                raise HTTPException(503, "Artifact temporarily unavailable")
            return FileResponse(path, media_type=artifact.media_type, filename=artifact.original_name,
                                headers={"X-Content-SHA256": artifact.content_sha256})

    @app.get("/v1/jobs/{job_id}/deliveries")
    def deliveries(job_id: str, caller=Depends(client)):
        with service.sessions() as session:
            service.require(session, caller.id, job_id)
            rows = session.execute(select(Delivery, Event.sequence).join(Event, Delivery.event_id == Event.id).where(Event.job_id == job_id).order_by(Event.sequence)).all()
            return {"items": [{"event_id": d.event_id, "sequence": seq, "status": d.status,
                               "attempts": d.attempts, "last_error": d.last_error} for d, seq in rows]}

    @app.post("/v1/jobs/{job_id}/deliveries/replay")
    def replay(job_id: str, caller=Depends(client)):
        with service.sessions.begin() as session:
            service.require(session, caller.id, job_id)
            rows = session.scalars(select(Delivery).join(Event, Delivery.event_id == Event.id).where(Event.job_id == job_id, Delivery.status == "failed").with_for_update()).all()
            for delivery in rows:
                delivery.status, delivery.attempts, delivery.available_at = "pending", 0, 0
                delivery.last_error = None
            return {"replayed": len(rows)}

    @app.post("/v1/mock/jobs", status_code=202, dependencies=[Depends(require_mock)])
    def mock_create(data: JobCreate, caller=Depends(client)):
        return service.create(caller.id, data)

    @app.post("/v1/mock/tick", dependencies=[Depends(require_mock)])
    def mock_tick(steps: int = Query(1, ge=1, le=10), caller=Depends(client)):
        # Deliberately client-scoped: cannot advance another caller's jobs.
        processed = sum(service.tick_inline(client_id=caller.id) for _ in range(steps))
        return {"processed_steps": processed, "mock": True}

    return app
