from __future__ import annotations

import os
from urllib.parse import urlsplit
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Client(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    token_file: Path
    webhook_url: str | None = None
    webhook_secret_file: Path | None = None
    gpu_monitor: bool = False

    @model_validator(mode="after")
    def webhook_pair(self):
        if bool(self.webhook_url) != bool(self.webhook_secret_file):
            raise ValueError("webhook_url and webhook_secret_file must be configured together")
        if self.webhook_url and not self.webhook_url.startswith(("http://", "https://")):
            raise ValueError("webhook URL must use HTTP(S)")
        return self


class GPUMonitor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["nvidia_smi", "remote", "mock"] = "nvidia_smi"
    agent_url: str | None = None
    token_file: Path | None = None
    mock_status: Literal["online", "offline", "unknown"] = "online"
    mock_utilization_percent: float = Field(default=0, ge=0, le=100)
    mock_memory_total_mib: float = Field(default=24576, ge=0)
    mock_memory_used_mib: float = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_remote(self):
        if self.mock_memory_used_mib > self.mock_memory_total_mib:
            raise ValueError("mock used memory cannot exceed total memory")
        if self.source == "remote":
            if not self.agent_url or not self.token_file:
                raise ValueError("remote GPU monitoring requires agent_url and token_file")
            validate_service_url(self.agent_url)
        elif self.agent_url or self.token_file:
            raise ValueError("agent credentials are only supported for remote monitoring")
        return self


def validate_service_url(value: str):
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("service URL must be HTTP(S), without credentials, query or fragment")


class SharedGPUPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_utilization_percent: float = Field(default=5, ge=0, le=100)
    max_memory_used_mib: float = Field(default=1024, ge=0)
    min_memory_free_mib: float = Field(default=8192, ge=0)
    idle_seconds: float = Field(default=60, ge=0, le=86400)


class GPUDevice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    node_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    gpu_uuid: str = Field(pattern=r"^GPU-[a-zA-Z0-9-]{1,100}$")
    mode: Literal["shared", "comfyui"]
    monitor: GPUMonitor | None = None
    comfyui_url: str | None = None
    enabled: bool = True
    shared_policy: SharedGPUPolicy = Field(default_factory=SharedGPUPolicy)

    @model_validator(mode="after")
    def validate_mode(self):
        if self.mode == "shared":
            if not self.monitor:
                raise ValueError("shared GPUs require a hardware monitor source")
        else:
            if not self.comfyui_url:
                raise ValueError("comfyui GPUs require comfyui_url")
        if self.comfyui_url:
            validate_service_url(self.comfyui_url)
        return self


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    database_url: str = "sqlite:///.runtime/executor.db"
    broker_url: str = "amqp://executor:executor@localhost:5672//"
    database_url_file: Path | None = None
    broker_url_file: Path | None = None
    storage_root: Path = Path(".runtime/files")
    backend: Literal["mock", "comfyui"] = "mock"
    mock_api_enabled: bool = False
    lease_seconds: int = Field(default=60, ge=10, le=3600)
    poll_seconds: float = Field(default=1, ge=0.1, le=60)
    max_attempts: int = Field(default=3, ge=1, le=10)
    webhook_max_attempts: int = Field(default=8, ge=1, le=20)
    max_result_bytes: int = Field(default=1048576, ge=1, le=10485760)
    clients: list[Client] = Field(min_length=1)
    gpus: list[GPUDevice] = Field(default_factory=list, max_length=128)
    gpu_probe_timeout_seconds: float = Field(default=3, ge=0.1, le=15)
    gpu_sample_max_age_seconds: int = Field(default=30, ge=5, le=300)
    gpu_agent_token_file: Path | None = None
    gpu_monitor_poll_seconds: float = Field(default=5, ge=0.1, le=60)

    @model_validator(mode="after")
    def unique_clients(self):
        if len({c.id for c in self.clients}) != len(self.clients):
            raise ValueError("client IDs must be unique")
        if len({g.id for g in self.gpus}) != len(self.gpus) or len({g.gpu_uuid for g in self.gpus}) != len(self.gpus):
            raise ValueError("GPU IDs and UUIDs must be unique")
        endpoints = [g.comfyui_url.rstrip("/") for g in self.gpus if g.comfyui_url]
        if len(set(endpoints)) != len(endpoints):
            raise ValueError("each ComfyUI instance can bind only one GPU")
        if any(g.monitor and g.monitor.source == "mock" for g in self.gpus) and not self.mock_api_enabled:
            raise ValueError("mock GPU monitoring requires mock_api_enabled=true")
        return self

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Settings":
        source = Path(path or os.environ.get("EXECUTOR_CONFIG", "config/local.yaml"))
        result = cls.model_validate(yaml.safe_load(source.read_text(encoding="utf-8")))
        for field in ("database_url", "broker_url"):
            secret = getattr(result, field + "_file")
            if secret:
                setattr(result, field, read_secret(secret))
        # Fail before serving requests if credentials are absent or duplicated.
        tokens = [read_secret(c.token_file) for c in result.clients]
        if len(set(tokens)) != len(tokens):
            raise ValueError("client credentials must be unique")
        for client in result.clients:
            if client.webhook_secret_file:
                read_secret(client.webhook_secret_file)
        for gpu in result.gpus:
            if gpu.monitor and gpu.monitor.token_file:
                read_secret(gpu.monitor.token_file)
        if result.gpu_agent_token_file:
            read_secret(result.gpu_agent_token_file)
        return result


def read_secret(path: Path) -> str:
    value = path.read_text(encoding="utf-8").strip()
    if len(value) < 32:
        raise ValueError(f"secret must contain at least 32 characters: {path}")
    return value
