from __future__ import annotations

import hashlib
import time
import uuid

from sqlalchemy import JSON, Float, Integer, String, UniqueConstraint, select, update, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.db import connect
from app.config import GPUDevice
from .protocol import fingerprint


class HubBase(DeclarativeBase):
    pass


class Node(HubBase):
    __tablename__ = 'agent_nodes'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    public_key: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(80))
    approved: Mapped[bool] = mapped_column(default=False)
    enabled: Mapped[bool] = mapped_column(default=True)
    last_seen: Mapped[float] = mapped_column(Float, default=0)
    boot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    platform: Mapped[str] = mapped_column(String(100), default='')
    version: Mapped[str] = mapped_column(String(32), default='1')
    capabilities: Mapped[dict] = mapped_column(JSON, default=dict)
    config: Mapped[list] = mapped_column(JSON, default=list)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    applied_revision: Mapped[int] = mapped_column(Integer, default=0)
    config_error: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[float] = mapped_column(Float)


class Device(HubBase):
    __tablename__ = 'agent_devices'
    gpu_uuid: Mapped[str] = mapped_column(String(104), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(36), index=True)
    config: Mapped[dict] = mapped_column(JSON)
    snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    received_at: Mapped[float] = mapped_column(Float, default=0)
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    allocation_version: Mapped[int] = mapped_column(Integer, default=0)


class Command(HubBase):
    __tablename__ = 'agent_commands'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(36), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON)
    acknowledged: Mapped[bool] = mapped_column(default=False)
    sent_at: Mapped[float] = mapped_column(Float, default=0)
    created_at: Mapped[float] = mapped_column(Float)


class Task(HubBase):
    __tablename__ = 'agent_tasks'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(128),unique=True)
    node_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    gpu_uuid: Mapped[str | None] = mapped_column(String(104), nullable=True)
    target_node: Mapped[str | None] = mapped_column(String(36), nullable=True)
    target_gpu: Mapped[str | None] = mapped_column(String(104), nullable=True)
    workflow: Mapped[str] = mapped_column(String(80))
    parameters: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), index=True)
    allocation_version: Mapped[int] = mapped_column(Integer, default=0)
    progress: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[float] = mapped_column(Float)


class Receipt(HubBase):
    __tablename__ = 'agent_event_receipts'
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(36), index=True)
    created_at: Mapped[float] = mapped_column(Float)


class NodeArtifact(HubBase):
    __tablename__ = 'agent_artifacts'
    __table_args__=(UniqueConstraint('task_id','slot'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), index=True)
    node_id: Mapped[str] = mapped_column(String(36))
    slot: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(80))
    storage_key: Mapped[str] = mapped_column(String(512), unique=True)
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)
    ready: Mapped[bool] = mapped_column(default=False)


class HubStore:
    def __init__(self, url):
        self.engine, self.sessions = connect(url)
        # Dedicated hub v1 schema; does not mutate the executor's existing v1 tables.
        with self.engine.begin() as connection:
            if self.engine.dialect.name == 'postgresql':
                connection.execute(text('SELECT pg_advisory_xact_lock(721953102)'))
            HubBase.metadata.create_all(connection)

    def register(self, hello):
        now = time.time()
        with self.sessions.begin() as session:
            node = session.get(Node, hello['node_id'])
            if node:
                if node.public_key != hello['public_key']:
                    raise ValueError('Node identity conflict')
                node.name = hello['name']
            else:
                if len(session.scalars(select(Node).where(Node.approved.is_(False),Node.enabled.is_(True))).all()) >= 64:
                    raise ValueError('Pending registration limit reached')
                node = Node(id=hello['node_id'], public_key=hello['public_key'], fingerprint=fingerprint(hello['public_key']),
                            name=hello['name'], created_at=now, config=[], capabilities={})
                session.add(node)
            node.last_seen, node.boot_id, node.platform = now, hello['boot_id'], hello['platform']
            node.capabilities = hello['capabilities']
            # Inventory is admitted only under this node identity. UUID theft is rejected.
            if not node.config:
                configs = []
                for value in hello['gpus']:
                    gpu = GPUDevice.model_validate(value)
                    existing = session.get(Device, gpu.gpu_uuid)
                    if existing and existing.node_id != node.id:
                        raise ValueError('GPU already belongs to another node')
                    gpu.node_id = node.id
                    gpu.id = f'n-{node.id[:8]}-{hashlib.sha256(gpu.gpu_uuid.encode()).hexdigest()[:12]}'
                    configs.append(gpu.model_dump(mode='json'))
                    if not existing:
                        session.add(Device(gpu_uuid=gpu.gpu_uuid, node_id=node.id, config=configs[-1], snapshot={}, received_at=0))
                node.config = configs
            return node.id

    def approve(self, node_id, approved=True):
        with self.sessions.begin() as session:
            node = session.get(Node, node_id)
            if not node:
                raise KeyError(node_id)
            node.approved = approved
            node.enabled = approved

    def configure(self, node_id, revision, configs, enabled):
        with self.sessions.begin() as session:
            node = session.scalar(select(Node).where(Node.id == node_id).with_for_update())
            if not node or not node.approved:
                raise ValueError('Node must be approved first')
            if node.revision != revision:
                raise ValueError('Configuration changed; reload and retry')
            devices = session.scalars(select(Device).where(Device.node_id == node_id)).all()
            known = {d.gpu_uuid for d in devices}
            if {g.gpu_uuid for g in configs} != known:
                raise ValueError('Configuration must preserve the registered GPU inventory; disable unused GPUs')
            if len({g.id for g in configs}) != len(configs):
                raise ValueError('Duplicate GPU IDs')
            urls = [g.comfyui_url.rstrip('/') for g in configs if g.comfyui_url]
            if len(set(urls)) != len(urls):
                raise ValueError('Each GPU requires a separate ComfyUI instance')
            for g in configs:
                if g.node_id != node_id or (g.monitor and g.monitor.source == 'remote'):
                    raise ValueError('Node must monitor its own GPUs')
                if g.monitor and g.monitor.source == 'mock' and not node.capabilities.get('mock_enabled'):
                    raise ValueError('Node does not permit mock devices')
            node.config = [g.model_dump(mode='json') for g in configs]
            node.enabled, node.revision, node.config_error = enabled, node.revision + 1, None
            for device in devices:
                device.config = next(g for g in node.config if g['gpu_uuid'] == device.gpu_uuid)
                device.received_at = 0
            return node.revision

    def nodes(self, connected=()):
        now = time.time()
        with self.sessions() as session:
            rows = session.scalars(select(Node).order_by(Node.created_at)).all()
            result = []
            for n in rows:
                age = now - n.last_seen
                state = ('pending' if n.enabled else 'revoked') if not n.approved else 'offline' if age >= 180 else 'unresponsive' if age >= 60 else 'online' if n.id in connected else 'disconnected'
                result.append({'id':n.id,'name':n.name,'fingerprint':n.fingerprint,'approved':n.approved,'enabled':n.enabled,
                    'state':state,'last_seen':n.last_seen,'platform':n.platform,'boot_id':n.boot_id,
                    'capabilities':n.capabilities,'gpus':n.config,'revision':n.revision,'applied_revision':n.applied_revision,
                    'config_error':n.config_error,'created_at':n.created_at})
            return result

    def snapshots(self, connected=()):
        nodes = {n['id']:n for n in self.nodes(connected)}
        with self.sessions() as session:
            result=[]
            for d in session.scalars(select(Device)):
                n=nodes[d.node_id]
                s=dict(d.snapshot)
                fresh=time.time()-d.received_at<=30
                ready=n['approved'] and n['enabled'] and d.config.get('enabled',True) and n['state']=='online' and fresh and n['revision']==n['applied_revision'] and d.task_id is None
                if not ready:
                    s.update(status='offline' if n['state'] in ('offline','disconnected','unresponsive') else 'unknown',
                             dispatch_eligible=False,eligibility_reason='node_not_ready')
                if d.task_id:
                    s.update(status='busy',dispatch_eligible=False,eligibility_reason='task_reserved')
                s.update(id=d.config['id'],node_id=d.node_id,gpu_uuid=d.gpu_uuid,mode=d.config['mode'],
                         agent_id=d.node_id,node_name=n['name'],task_id=d.task_id,received_at=d.received_at)
                result.append(s)
            return result

    def tasks(self):
        with self.sessions() as session:
            return [task_dict(t) for t in session.scalars(select(Task).order_by(Task.created_at.desc()).limit(100))]


def task_dict(t):
    return {k:getattr(t,k) for k in ('id','node_id','gpu_uuid','target_node','target_gpu','workflow','parameters','status','allocation_version','progress','result','created_at','updated_at')}
