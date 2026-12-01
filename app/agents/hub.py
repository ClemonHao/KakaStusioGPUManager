"""Persistent node hub and short-step task dispatch. Browser auth is supplied by the portal."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import tempfile
import time
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.config import GPUDevice
from app.gpus import HardwareSample
from app.storage import LocalStorage, make_storage_key
from .protocol import decode, fingerprint, identity, public, sign, verify
from .store import HubStore, Node, Device, Command, Task, Receipt, NodeArtifact

log = logging.getLogger(__name__)
TERMINAL = {'succeeded','failed','cancelled','rejected'}


class Channel:
    def __init__(self, socket, key, session_id, boot_id):
        self.socket,self.key,self.session_id,self.boot_id=socket,key,session_id,boot_id
        self.lock=asyncio.Lock()
        self.outgoing=0
        self.incoming=0

    async def send(self, kind, payload):
        async with self.lock:
            self.outgoing+=1
            await asyncio.wait_for(self.socket.send_json(sign(self.key,{'version':1,'type':kind,'session_id':self.session_id,
                'sequence':self.outgoing,'payload':payload})),timeout=10)


class AgentHub:
    def __init__(self, root: Path, database_url=None, advertise=True):
        self.root=Path(root)
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.key=identity(self.root/'hub.key')
        self.public_key=public(self.key)
        self.fingerprint=fingerprint(self.public_key)
        self.cluster_id=self.fingerprint[:24]
        self.store=HubStore(database_url or f'sqlite:///{self.root / "hub.sqlite"}')
        self.files=LocalStorage(self.root/'files')
        self.channels={}
        self.advertise=advertise
        self.advertisement=None
        self.discovery_error=None
        self.dispatch_lock=asyncio.Lock()
        self.instance_lock=None

    async def start(self):
        from app.filelock import exclusive_lock
        lock=exclusive_lock(self.root/'hub.lock',timeout=0)
        lock.__enter__()
        self.instance_lock=lock
        if self.advertise:
            try:
                from .discovery import Advertisement
                override=os.environ.get('KAKA_AGENT_ADVERTISE_HOST')
                self.advertisement=await asyncio.to_thread(Advertisement,self.cluster_id,self.fingerprint,4175,[override] if override else None)
            except Exception:
                self.discovery_error='mDNS 不可用，可通过指定中心地址连接'
                log.warning('LAN discovery advertisement unavailable')

    async def close(self):
        for channel in list(self.channels.values()):
            try: await channel.socket.close(code=1012)
            except Exception: pass
        if self.advertisement:
            await asyncio.to_thread(self.advertisement.close)
        self.store.engine.dispose()
        if self.instance_lock:
            self.instance_lock.__exit__(None,None,None)
            self.instance_lock=None

    def info(self):
        from .discovery import local_addresses, PATH
        addresses=local_addresses()
        return {'cluster_id':self.cluster_id,'fingerprint':self.fingerprint,'public_key':self.public_key,
            'socket_path':PATH,'addresses':addresses,'discovery_enabled':self.advertisement is not None,
            'discovery_error':self.discovery_error,'heartbeat_seconds':15,'unresponsive_seconds':60,
            'offline_seconds':180,'sample_seconds':5,'ping_seconds':30,
            'agent_config':{'name':'my-computer','server_url':None,'discovery':True,
                'hub_fingerprint':self.fingerprint,'allow_insecure_lan':True,'state_dir':'./data','gpus':[]}}

    async def connect(self, socket: WebSocket):
        # Node authentication is signature based, never browser cookies.
        await socket.accept()
        session_id=str(uuid.uuid4())
        challenge={'version':1,'type':'challenge','session_id':session_id,'nonce':secrets.token_hex(32),
                   'cluster_id':self.cluster_id,'public_key':self.public_key}
        await socket.send_json(sign(self.key,challenge))
        channel=None
        node_id=None
        try:
            message=decode(await asyncio.wait_for(socket.receive_text(),10))
            hello=message.get('payload',{})
            for field in ('node_id','boot_id'):
                uuid.UUID(hello[field])
            if not isinstance(hello.get('name'),str) or not 1<=len(hello['name'])<=80:
                raise ValueError('Invalid node name')
            if len(hello.get('gpus',[]))>32 or len(hello.get('capabilities',{}))>20:
                raise ValueError('Inventory too large')
            hello['platform']=str(hello.get('platform',''))[:100]
            verified=verify(hello['public_key'],message)
            if verified.get('session_id')!=session_id or hello.get('nonce')!=challenge['nonce'] or verified.get('type')!='node.hello':
                raise ValueError('Handshake mismatch')
            previous=self.channels.get(hello['node_id'])
            if previous and previous.boot_id!=hello['boot_id']:
                raise ValueError('Duplicate live node identity')
            node_id=await asyncio.to_thread(self.store.register,hello)
            if previous:
                await previous.socket.close(code=1012)
            channel=Channel(socket,self.key,session_id,hello['boot_id'])
            self.channels[node_id]=channel
            await channel.send('node.welcome',{'node_id':node_id,'heartbeat_seconds':15,'sample_seconds':5})
            with self.store.sessions() as s:
                node=s.get(Node,node_id)
                approved=node.approved
            await channel.send('node.authorization',{'approved':approved})
            while True:
                incoming=decode(await asyncio.wait_for(socket.receive_text(),65))
                body=verify(hello['public_key'],incoming)
                if self.channels.get(node_id) is not channel or body.get('session_id')!=session_id or body.get('sequence',0)<=channel.incoming:
                    raise ValueError('Stale session')
                channel.incoming=body['sequence']
                event_id=await asyncio.to_thread(self.receive,node_id,body['type'],body.get('payload',{}))
                if event_id:
                    await channel.send('event.ack',{'event_id':event_id})
        except (WebSocketDisconnect, asyncio.TimeoutError):
            pass
        except Exception as error:
            log.warning('Agent session rejected or interrupted (%s)',type(error).__name__)
            try: await socket.close(code=1008)
            except Exception: pass
        finally:
            if node_id and self.channels.get(node_id) is channel:
                self.channels.pop(node_id,None)

    def receive(self,node_id,kind,payload):
        now=time.time()
        with self.store.sessions.begin() as s:
            node=s.scalar(select(Node).where(Node.id==node_id).with_for_update())
            node.last_seen=now
            if kind=='command.received':
                command=s.get(Command,payload.get('command_id'))
                if command and command.node_id==node_id:
                    command.acknowledged=True
                return None
            if kind in ('node.heartbeat','node.snapshot'):
                if node.approved and payload.get('applied_revision')==node.revision:
                    for snapshot in payload.get('gpus',[])[:32]:
                        d=s.get(Device,snapshot.get('gpu_uuid'))
                        if not d or d.node_id!=node_id:
                            raise ValueError('Unregistered GPU')
                        hardware=snapshot.get('hardware')
                        if hardware:
                            hardware=HardwareSample.model_validate(hardware).model_dump()
                            if hardware['gpu_uuid']!=d.gpu_uuid:
                                raise ValueError('GPU sample identity mismatch')
                        allowed=('id','gpu_uuid','mode','status','queue','error_code','dispatch_eligible','eligibility_reason','idle_for_seconds','observed_at')
                        clean={k:snapshot.get(k) for k in allowed}
                        clean['hardware']=hardware
                        fresh=abs(now-float(clean.get('observed_at') or 0))<=30
                        if not fresh:
                            clean.update(status='unknown',dispatch_eligible=False,eligibility_reason='stale_gpu_sample')
                        d.snapshot,d.received_at=clean,now
                # Reconnection reports task ownership; missing reports never free a GPU.
                # Reliable task events (with execution version) restore task state.
                # A bare task ID in a heartbeat is not evidence of an accepted attempt.
                return None
            if kind=='config.applied':
                if node.approved and payload.get('revision')==node.revision:
                    node.applied_revision=node.revision
                    node.config_error=None
                return None
            if kind=='config.rejected':
                node.config_error=str(payload.get('reason','config_rejected'))[:100]
                return None
            if not node.approved or kind!='task.event':
                return None
            event_id=payload.get('event_id')
            uuid.UUID(event_id)
            if s.get(Receipt,event_id):
                return event_id
            task=s.get(Task,payload.get('task_id'))
            if not task or task.node_id!=node_id or task.allocation_version!=payload.get('allocation_version'):
                raise ValueError('Task ownership mismatch')
            if task.status not in TERMINAL:
                state=payload.get('state')
                if state not in ('accepted','running','collecting','uncertain','succeeded','failed','cancelled','rejected'):
                    raise ValueError('Invalid execution state')
                if state=='succeeded':
                    required=s.scalars(select(NodeArtifact).where(NodeArtifact.task_id==task.id)).all()
                    if any(not a.ready for a in required):
                        raise ValueError('Result upload not finished')
                    result=payload.get('result',{})
                    claimed={a.get('id') for a in result.get('artifacts',[]) if isinstance(a,dict)}
                    if not claimed or claimed!={a.id for a in required if a.ready}:
                        raise ValueError('Result must reference the verified task artifacts')
                    if len(json.dumps(result))>32768:
                        raise ValueError('Result metadata too large')
                    task.result={'mock':node.capabilities.get('workflows',{}).get(task.workflow,{}).get('type')=='mock',
                        'artifacts':[{'id':a.id,'filename':a.filename,'media_type':a.media_type,'sha256':a.sha256,'size':a.size,
                                      'download_url':'/api/gpu/artifacts/'+a.id+'/content'} for a in required]}
                task.status='queued' if state=='rejected' and payload.get('retryable') else state
                task.progress={'stage':str(payload.get('stage',state))[:100]}
                task.updated_at=now
                if state in TERMINAL:
                    d=s.get(Device,task.gpu_uuid)
                    if d and d.task_id==task.id:
                        d.task_id=None
                        d.received_at=0  # Require a NEW sample before assigning another task.
                    if task.status=='queued':
                        task.node_id,task.gpu_uuid=None,None
                if payload.get('command_id'):
                    command=s.get(Command,payload['command_id'])
                    if command and command.node_id==node_id:
                        command.acknowledged=True
            s.add(Receipt(id=event_id,node_id=node_id,created_at=now))
            return event_id

    def create_task(self,workflow,parameters,node_id=None,gpu_uuid=None,request_key=None):
        request_key=request_key or str(uuid.uuid4())
        try:
            return self._create_task(workflow,parameters,node_id,gpu_uuid,request_key)
        except IntegrityError:
            with self.store.sessions() as s:
                existing=s.scalar(select(Task).where(Task.request_key==request_key))
                if not existing:raise
                if (existing.workflow,existing.parameters,existing.target_node,existing.target_gpu)!=(workflow,parameters,node_id,gpu_uuid):
                    raise ValueError('Idempotency key reused with different content')
                return existing.id

    def _create_task(self,workflow,parameters,node_id=None,gpu_uuid=None,request_key=None):
        if len(json.dumps(parameters,allow_nan=False))>16384:
            raise ValueError('Parameters too large')
        task_id=str(uuid.uuid4())
        request_key=request_key or str(uuid.uuid4())
        with self.store.sessions.begin() as s:
            existing=s.scalar(select(Task).where(Task.request_key==request_key))
            if existing:
                if (existing.workflow,existing.parameters,existing.target_node,existing.target_gpu)!=(workflow,parameters,node_id,gpu_uuid):
                    raise ValueError('Idempotency key reused with different content')
                return existing.id
            if node_id:
                node=s.get(Node,node_id)
                if not node or not node.approved:
                    raise ValueError('Node must be approved')
            s.add(Task(id=task_id,request_key=request_key,target_node=node_id,target_gpu=gpu_uuid,workflow=workflow,parameters=parameters,
                status='queued',created_at=time.time(),updated_at=time.time()))
        return task_id

    def allocate(self):
        snapshots={g['gpu_uuid']:g for g in self.store.snapshots(self.channels)}
        with self.store.sessions.begin() as s:
            tasks=s.scalars(select(Task).where(Task.status=='queued').order_by(Task.created_at).limit(20).with_for_update(skip_locked=True)).all()
            devices=s.scalars(select(Device).where(Device.task_id.is_(None)).with_for_update(skip_locked=True)).all()
            devices.sort(key=lambda d:d.config['mode']=='shared')
            for task in tasks:
                for d in devices:
                    snapshot=snapshots.get(d.gpu_uuid,{})
                    node=s.get(Node,d.node_id)
                    if d.task_id or not d.config.get('enabled',True) or not snapshot.get('dispatch_eligible') or not node or not node.approved or not node.enabled:
                        continue
                    if node.id not in self.channels or time.time()-node.last_seen>60 or time.time()-d.received_at>30 or node.applied_revision!=node.revision:
                        continue
                    if (task.target_node and task.target_node!=node.id) or (task.target_gpu and task.target_gpu!=d.gpu_uuid):
                        continue
                    workflows=node.capabilities.get('workflows',{})
                    if task.workflow not in workflows:
                        continue
                    d.allocation_version+=1
                    d.task_id=task.id
                    task.node_id,task.gpu_uuid=node.id,d.gpu_uuid
                    task.allocation_version+=1
                    task.status,task.updated_at='assigned',time.time()
                    command=Command(id=str(uuid.uuid4()),node_id=node.id,kind='task.run',created_at=time.time(),
                        payload={'task_id':task.id,'gpu_uuid':d.gpu_uuid,'allocation_version':task.allocation_version,
                                 'workflow':task.workflow,'workflow_hash':workflows[task.workflow]['hash'],
                                 'parameters':task.parameters,'config_revision':node.revision})
                    s.add(command)
                    break

    async def tick(self):
        async with self.dispatch_lock:
            await asyncio.to_thread(self.allocate)
            for node_id,channel in list(self.channels.items()):
                try:
                    with self.store.sessions() as s:
                        node=s.get(Node,node_id)
                        if not node:
                            continue
                        auth={'approved':node.approved,'enabled':node.enabled}
                        configuration={'revision':node.revision,'gpus':node.config,'enabled':node.enabled} if node.approved and node.applied_revision!=node.revision else None
                        commands=[(c.id,c.kind,c.payload) for c in s.scalars(select(Command).where(Command.node_id==node_id,Command.acknowledged.is_(False),Command.sent_at<time.time()-10).order_by(Command.created_at).limit(20)) if node.enabled or c.kind=='task.cancel'] if node.approved else []
                    await channel.send('node.authorization',auth)
                    if configuration:
                        await channel.send('config.apply',configuration)
                    for command_id,kind,payload in commands:
                        await channel.send(kind,{**payload,'command_id':command_id})
                        with self.store.sessions.begin() as s:
                            s.execute(update(Command).where(Command.id==command_id).values(sent_at=time.time()))
                except Exception:
                    try: await channel.socket.close(code=1012)
                    except Exception: pass
                    if self.channels.get(node_id) is channel:
                        self.channels.pop(node_id,None)

    def cancel(self,task_id):
        with self.store.sessions.begin() as s:
            task=s.scalar(select(Task).where(Task.id==task_id).with_for_update())
            if not task:
                raise KeyError(task_id)
            if task.status=='queued':
                task.status='cancelled'
            elif task.status not in TERMINAL:
                s.add(Command(id=str(uuid.uuid4()),node_id=task.node_id,kind='task.cancel',created_at=time.time(),
                    payload={'task_id':task.id,'gpu_uuid':task.gpu_uuid,'allocation_version':task.allocation_version}))
                task.status='cancel_requested'
            task.updated_at=time.time()

    def authenticate_http(self,proof,path,method):
        try:
            message=decode(base64.b64decode(proof,validate=True).decode())
            with self.store.sessions() as s:
                node=s.get(Node,message['node_id'])
                if not node or not node.approved:
                    raise ValueError('Unapproved node')
                body=verify(node.public_key,message)
            if body['path']!=path or body['method']!=method or abs(time.time()-body['timestamp'])>300:
                raise ValueError('Invalid request proof')
            return body
        except Exception:
            raise HTTPException(401,'Invalid node request signature')

    def reserve_artifact(self,proof):
        p=proof['payload']
        if p['media_type'] not in ('application/json','video/mp4','image/png','image/jpeg','audio/wav') or not 0<=p['size']<=1024**3:
            raise ValueError('Unsupported or oversized result')
        if len(p['sha256'])!=64 or any(c not in '0123456789abcdef' for c in p['sha256']):
            raise ValueError('Invalid checksum')
        if not 1<=len(p['slot'])<=64 or not 1<=len(p['filename'])<=255 or any(c in p['filename'] for c in '/\\\r\n'):
            raise ValueError('Invalid output identity')
        with self.store.sessions.begin() as s:
            task=s.scalar(select(Task).where(Task.id==p['task_id']).with_for_update())
            if not task or task.node_id!=proof['node_id'] or task.allocation_version!=p['allocation_version'] or task.status in TERMINAL:
                raise ValueError('Task is not active on this node')
            existing=s.scalar(select(NodeArtifact).where(NodeArtifact.task_id==task.id,NodeArtifact.slot==p['slot']))
            if existing:
                if (existing.sha256,existing.size)!=(p['sha256'],p['size']):
                    raise ValueError('Result differs from reserved output')
                return existing.id
            key=make_storage_key(client_id='node-'+proof['node_id'],job_id=task.id,attempt_id=str(task.allocation_version),
                original_name=p['filename'],actor_id=proof['node_id'],created_at=datetime.now(timezone.utc).isoformat(timespec='microseconds'),
                nonce=secrets.token_hex(32),output_slot=p['slot'],media_type=p['media_type'])
            artifact=NodeArtifact(id=str(uuid.uuid4()),task_id=task.id,node_id=proof['node_id'],slot=p['slot'],filename=p['filename'],
                media_type=p['media_type'],storage_key=key,sha256=p['sha256'],size=p['size'],ready=False)
            s.add(artifact)
            return artifact.id

    async def upload(self,artifact_id,proof,request):
        with self.store.sessions() as s:
            artifact=s.get(NodeArtifact,artifact_id)
            if not artifact or artifact.node_id!=proof['node_id'] or proof['payload']!={'sha256':artifact.sha256,'size':artifact.size}:
                raise HTTPException(403,'Result ownership mismatch')
            expected_size,expected_hash,key=artifact.size,artifact.sha256,artifact.storage_key
        target=self.files.path(key)
        target.parent.mkdir(parents=True,exist_ok=True)
        descriptor,name=tempfile.mkstemp(prefix='.upload-',dir=target.parent)
        digest=hashlib.sha256()
        size=0
        try:
            with os.fdopen(descriptor,'wb') as stream:
                async for chunk in request.stream():
                    size+=len(chunk)
                    if size>expected_size:
                        raise HTTPException(413,'Result exceeds reserved size')
                    digest.update(chunk)
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if size!=expected_size or digest.hexdigest()!=expected_hash:
                raise HTTPException(422,'Result checksum mismatch')
            try:
                os.link(name,target)
            except FileExistsError:
                with target.open('rb') as stream:
                    existing=hashlib.file_digest(stream,'sha256').hexdigest()
                if existing!=expected_hash:
                    raise HTTPException(409,'Existing result cannot be overwritten')
            if os.name=='posix':
                directory=os.open(target.parent,os.O_RDONLY)
                try:os.fsync(directory)
                finally:os.close(directory)
            with self.store.sessions.begin() as s:
                s.get(NodeArtifact,artifact_id).ready=True
            return {'id':artifact_id,'sha256':expected_hash,'size':size}
        finally:
            Path(name).unlink(missing_ok=True)
