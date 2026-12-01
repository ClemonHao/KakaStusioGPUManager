from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator
import yaml

from app.config import GPUDevice


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    name: str = Field(min_length=1, max_length=80)
    state_dir: Path = Path('.agent')
    server_url: str | None = None
    hub_fingerprint: str = Field(pattern=r'^[a-f0-9]{64}$')
    discovery: bool = True
    allow_insecure_lan: bool = False
    heartbeat_seconds: float = Field(default=15, ge=0.1, le=300)
    sample_seconds: float = Field(default=5, ge=0.1, le=60)
    report_seconds: float = Field(default=15, ge=0.1, le=60)
    mock_enabled: bool = False
    gpus: list[GPUDevice] = Field(default_factory=list, max_length=32)
    workflows: dict[str, dict] = Field(default_factory=dict, max_length=50)

    @model_validator(mode='after')
    def valid(self):
        if self.server_url:
            url = urlsplit(self.server_url)
            if url.scheme not in ('ws', 'wss') or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError('Invalid hub URL')
            if url.scheme == 'ws' and not self.allow_insecure_lan:
                raise ValueError('LAN ws requires allow_insecure_lan=true; otherwise use wss')
        if not self.server_url and not self.discovery:
            raise ValueError('Configure a hub URL or enable discovery')
        if len({g.gpu_uuid for g in self.gpus}) != len(self.gpus) or len({g.id for g in self.gpus}) != len(self.gpus):
            raise ValueError('Duplicate GPU identity')
        if any(g.monitor and g.monitor.source == 'mock' for g in self.gpus) and not self.mock_enabled:
            raise ValueError('Mock GPUs must be explicitly enabled')
        if any(g.monitor and g.monitor.source == 'remote' for g in self.gpus):
            raise ValueError('Agent must collect its own local GPUs')
        return self

    @classmethod
    def load(cls, path):
        path = Path(path).resolve()
        value = cls.model_validate(yaml.safe_load(path.read_text(encoding='utf-8-sig')))
        if not value.state_dir.is_absolute():
            value.state_dir = path.parent / value.state_dir
        for workflow in value.workflows.values():
            for key in ('file', 'output_root'):
                if workflow.get(key) and not Path(workflow[key]).is_absolute():
                    workflow[key] = str(path.parent / workflow[key])
        return value
