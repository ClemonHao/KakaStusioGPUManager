"""GPU management surface: Kaka authentication, external executor configuration, live probes."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import threading

from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
import yaml

from app.config import GPUDevice, GPUMonitor, Settings, SharedGPUPolicy
from app.gpus import GPUMonitorService
from app.filelock import exclusive_lock
ROOT = Path(__file__).resolve().parents[1]

log = logging.getLogger(__name__)


class GPUForm(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    node_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,64}$')
    gpu_uuid: str = Field(pattern=r'^GPU-[a-zA-Z0-9-]{1,100}$')
    mode: str
    enabled: bool = True
    comfyui_url: str | None = None
    monitor_source: str | None = None
    agent_url: str | None = None
    shared_policy: SharedGPUPolicy = Field(default_factory=SharedGPUPolicy)


class ConfigWrite(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    gpus: list[GPUForm] = Field(max_length=128)
    poll_seconds: float = Field(default=5, ge=0.1, le=60)


class GPUConsole:
    def __init__(self, config_path=None, executor_root=None, agent_token=None, *, audit_event=None, runtime_root=None):
        self.root = Path(executor_root or os.getenv('KAKA_EXECUTOR_ROOT', str(ROOT))).resolve()
        self.runtime_root = Path(runtime_root or self.root).resolve()
        self.audit_event = audit_event or (lambda *args, **kwargs: None)
        self.path = Path(config_path or os.getenv('KAKA_GPU_CONFIG', str(self.root / 'config/local.yaml'))).resolve()
        self.agent_token = Path(agent_token or os.getenv('KAKA_GPU_AGENT_TOKEN_FILE', str(self.root / '.runtime/secrets/gpu_agent_token'))).resolve()
        self.lock = threading.RLock()
        self.monitor = None
        self.loaded_revision = None
        self.last_error = None
        self.hub = None

    def _read(self):
        try:
            raw = self.path.read_bytes()
            data = yaml.safe_load(raw)
            settings = Settings.model_validate(data)
        except (OSError, ValueError, yaml.YAMLError):
            raise HTTPException(503, '无法读取执行引擎配置，请检查服务端配置文件')
        # Relative secret paths follow the executor checkout, not this portal's cwd.
        for gpu in settings.gpus:
            if gpu.monitor and gpu.monitor.token_file and not gpu.monitor.token_file.is_absolute():
                gpu.monitor.token_file = self.runtime_root / gpu.monitor.token_file
        return raw, data, settings, hashlib.sha256(raw).hexdigest()

    def _runtime(self):
        with self.lock:
            raw, data, settings, revision = self._read()
            if revision != self.loaded_revision:
                self.monitor = GPUMonitorService(settings)
                self.loaded_revision = revision
            return self.monitor, settings, revision

    def config(self):
        monitor, settings, revision = self._runtime()
        return {'revision': revision, 'poll_seconds': settings.gpu_monitor_poll_seconds,
                'gpus': [self._public(g) for g in settings.gpus], 'scheduler_integrated': False,
                'mock_enabled': settings.mock_api_enabled,
                'remote_agent_credential_configured': self.agent_token.is_file()}

    @staticmethod
    def _public(gpu):
        return {'id': gpu.id, 'node_id': gpu.node_id, 'gpu_uuid': gpu.gpu_uuid,
                'mode': gpu.mode, 'enabled': gpu.enabled, 'comfyui_url': gpu.comfyui_url,
                'monitor_source': gpu.monitor.source if gpu.monitor else None,
                'agent_url': gpu.monitor.agent_url if gpu.monitor else None,
                'shared_policy': gpu.shared_policy.model_dump()}

    def status(self):
        monitor, settings, revision = self._runtime()
        items=monitor.list()
        if self.hub:items.extend(self.hub.store.snapshots(self.hub.channels))
        return {'revision': revision, 'items': items, 'scheduler_integrated': self.hub is not None}

    @contextmanager
    def _file_lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_lock(self.path.parent / (self.path.name + '.lock')):
            yield

    def save(self, change: ConfigWrite, actor):
        with self.lock, self._file_lock():
            raw, data, settings, revision = self._read()
            if change.revision != revision:
                raise HTTPException(409, '配置已被其他人修改，请重新加载后再保存')
            existing = {g['id']: g for g in data.get('gpus', [])}
            output = []
            try:
                for form in change.gpus:
                    gpu = form.model_dump(exclude={'monitor_source', 'agent_url'})
                    old_monitor = existing.get(form.id, {}).get('monitor') or {}
                    if form.monitor_source:
                        monitor = {'source': form.monitor_source}
                        if form.monitor_source == 'remote':
                            token = old_monitor.get('token_file') if old_monitor.get('source') == 'remote' else str(self.agent_token)
                            token_path = Path(token)
                            if not token_path.is_absolute():
                                token_path = self.runtime_root / token_path
                            # No filesystem path or secret value is accepted from the browser.
                            if not token_path.is_file():
                                raise HTTPException(422, '远程 Agent 密钥未配置，请先在服务端配置节点凭证')
                            monitor.update(agent_url=form.agent_url, token_file=token)
                        elif form.monitor_source == 'mock':
                            monitor.update({k: v for k, v in old_monitor.items() if k.startswith('mock_')})
                        gpu['monitor'] = monitor
                    else:
                        gpu['monitor'] = None
                    validated = GPUDevice.model_validate(gpu)
                    output.append(validated.model_dump(mode='json'))
                candidate = dict(data, gpus=output, gpu_monitor_poll_seconds=change.poll_seconds)
                Settings.model_validate(candidate)
            except ValidationError:
                raise HTTPException(422, '配置无效：请检查模式、GPU UUID、实例地址、监控来源及是否重复')
            encoded = yaml.safe_dump(candidate, allow_unicode=True, sort_keys=False).encode()
            # Audit and config are separate stores: mark intent first, then outcome.
            self.audit_event(actor, 'gpu.config_save_requested', 'gpu-config',
                             {'gpu_ids': [g['id'] for g in output], 'previous_revision': revision})
            self._atomic(self.path.with_suffix(self.path.suffix + '.previous'), raw)
            self._atomic(self.path, encoded)
            self.loaded_revision = None
            self.audit_event(actor, 'gpu.config_saved', 'gpu-config',
                             {'gpu_ids': [g['id'] for g in output], 'revision': hashlib.sha256(encoded).hexdigest()})
            return self.config()

    @staticmethod
    def _atomic(path, content):
        descriptor, name = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            if os.name == 'posix':
                parent = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
        finally:
            Path(name).unlink(missing_ok=True)

    async def poll(self):
        while True:
            try:
                monitor, settings, _ = await asyncio.to_thread(self._runtime)
                await asyncio.to_thread(monitor.list)
                interval = settings.gpu_monitor_poll_seconds
            except Exception:
                interval = 5
                log.warning('GPU console monitoring cycle failed')
            await asyncio.sleep(interval)


def install_routes(app, current, console):
    def admin(user=Depends(current)):
        if user['role'] != 'admin' or 'system.manage' not in user['permissions']:
            raise HTTPException(403, 'GPU 配置仅向系统管理员开放')
        return user

    @app.get('/api/gpu/config')
    def config(_=Depends(admin)):
        return console.config()

    @app.put('/api/gpu/config')
    def save(change: ConfigWrite, user=Depends(admin)):
        try:
            return console.save(change, user)
        except OSError:
            raise HTTPException(503, '配置保存失败，请检查服务端文件权限；重新加载以确认当前配置')

    @app.get('/api/gpu/status')
    def status(_=Depends(admin)):
        return console.status()
