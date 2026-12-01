"""Optional read-only hardware agent. No database, queue, or Docker socket required."""
import hmac

from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import Settings, read_secret
from .gpus import GPUMonitorService


def create_gpu_agent(settings: Settings):
    if not settings.gpu_agent_token_file:
        raise ValueError("gpu_agent_token_file is required")
    read_secret(settings.gpu_agent_token_file)
    app = FastAPI(title="Read-only GPU Agent")
    security = HTTPBearer(auto_error=False)
    monitor = GPUMonitorService(settings)

    def authorized(credentials: HTTPAuthorizationCredentials | None = Depends(security)):
        if not credentials or not hmac.compare_digest(credentials.credentials.encode(), read_secret(settings.gpu_agent_token_file).encode()):
            raise HTTPException(401, "Invalid node credential")

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/internal/gpus/{gpu_uuid}", dependencies=[Depends(authorized)])
    def hardware(gpu_uuid: str):
        gpu = next((g for g in settings.gpus if g.enabled and g.gpu_uuid == gpu_uuid and g.monitor and g.monitor.source in ("nvidia_smi", "mock")), None)
        if not gpu:
            raise HTTPException(404, "GPU not configured for local monitoring")
        return monitor.hardware(gpu, local_only=True).model_dump()

    return app
