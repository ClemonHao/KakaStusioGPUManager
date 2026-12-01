from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from pathlib import Path
import platform
import random
import socket
import subprocess
import time
import uuid
from urllib.parse import urlsplit

import httpx
from websockets.asyncio.client import connect

from app.config import Client, GPUDevice, Settings
from app.gpus import GPUMonitorService
from app.storage import canonical_json
from app.nvidia import run_nvidia_smi
from .config import AgentConfig
from .journal import Journal
from .protocol import MAX_MESSAGE_BYTES, decode, fingerprint, identity, public, sign, verify
from .runner import Runner, workflow_capabilities

log=logging.getLogger(__name__)


def detect_gpus(node_id):
    try:
        result=run_nvidia_smi(['--query-gpu=uuid','--format=csv,noheader'],timeout=5)
        if result.returncode:return []
        return [GPUDevice(id='gpu-'+str(i),node_id=node_id,gpu_uuid=value.strip(),mode='shared',monitor={'source':'nvidia_smi'})
                for i,value in enumerate(dict.fromkeys(line.strip().lstrip('\ufeff') for line in result.stdout.splitlines())) if value]
    except (OSError,subprocess.TimeoutExpired,ValueError):
        return []


class Agent:
    def __init__(self,config:AgentConfig):
        self.config=config
        config.state_dir.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.key=identity(config.state_dir/'node.key')
        self.public_key=public(self.key)
        self.journal=Journal(config.state_dir/'journal.sqlite')
        self.node_id=self.journal.get('node_id')
        self.boot_id=str(uuid.uuid4())
        detected=config.gpus or detect_gpus(self.node_id)
        saved=self.journal.get('config')
        self.gpus=[GPUDevice.model_validate(g) for g in saved['gpus']] if saved else detected
        self.known={g.gpu_uuid for g in detected+self.gpus}
        self.allowed_hosts={'127.0.0.1','localhost','::1'} | {urlsplit(g.comfyui_url).hostname for g in config.gpus if g.comfyui_url}
        self.monitor=self._monitor(self.gpus)
        self.capabilities={'workflows':workflow_capabilities(config),'mock_enabled':config.mock_enabled,
                           'agent_version':'1','provider':'nvidia' if self.gpus else 'no_supported_gpu'}
        self.approved=False
        self.enabled=False
        self.socket=None
        self.hub_url=None
        self.session_id=None
        self.outgoing=0
        self.incoming=0
        self.send_lock=asyncio.Lock()
        self.executing={}
        self.runner=Runner(self)
        self.snapshot=[]
        self.finder=None
        self.stop_event=asyncio.Event()

    def _monitor(self,gpus):
        settings=Settings(clients=[Client(id='node',token_file=Path('unused'))],gpus=gpus,
                          mock_api_enabled=self.config.mock_enabled,gpu_monitor_poll_seconds=self.config.sample_seconds)
        # Explicit test endpoint: only simulated cards use mock queues, never arbitrary real URLs.
        agent=self
        class Transport(httpx.BaseTransport):
            def handle_request(self,request):
                if request.url.host=='mock.invalid' and agent.config.mock_enabled:
                    return httpx.Response(200,json={'queue_running':[],'queue_pending':[]})
                with httpx.HTTPTransport() as real:
                    response=real.handle_request(request)
                    response.read()
                    return response
        return GPUMonitorService(settings,Transport())

    async def send(self,kind,payload):
        if not self.socket:return
        async with self.send_lock:
            self.outgoing+=1
            packet=sign(self.key,{'version':1,'type':kind,'session_id':self.session_id,'sequence':self.outgoing,'payload':payload})
            await asyncio.wait_for(self.socket.send(json.dumps(packet,ensure_ascii=False)),10)

    async def sample_loop(self):
        last_report=0
        previous=None
        while not self.stop_event.is_set():
            self.snapshot=await asyncio.to_thread(self.monitor.list)
            busy={self.journal.execution(e)['payload']['gpu_uuid'] for e in self.journal.unfinished()}
            for sample in self.snapshot:
                if sample['gpu_uuid'] in busy:
                    sample.update(status='busy',dispatch_eligible=False,eligibility_reason='local_task_reserved')
            signature=[(s.get('gpu_uuid'),s.get('status'),s.get('dispatch_eligible'),s.get('queue')) for s in self.snapshot]
            if self.socket and (signature!=previous or time.monotonic()-last_report>=self.config.report_seconds):
                try:await self.send('node.snapshot',self._heartbeat())
                except Exception:pass
                else:
                    last_report=time.monotonic()
                    previous=signature
            await asyncio.sleep(self.config.sample_seconds)

    def _heartbeat(self):
        return {'gpus':self.snapshot,'active_tasks':[self.journal.execution(e)['task_id'] for e in self.journal.unfinished()],
                'applied_revision':(self.journal.get('config') or {}).get('revision',0)}

    async def heartbeat_loop(self):
        while True:
            await self.send('node.heartbeat',self._heartbeat())
            await asyncio.sleep(self.config.heartbeat_seconds)

    async def event_loop(self):
        while True:
            for event in self.journal.pending():
                await self.send('task.event',event)
            await asyncio.sleep(1)

    def apply_config(self,payload):
        revision=payload['revision']
        old=self.journal.get('config')
        if old and revision<old['revision']:raise ValueError('stale_config')
        if old and revision==old['revision']:
            if old!=payload:raise ValueError('config_version_conflict')
            return
        if self.journal.unfinished():raise ValueError('waiting_for_running_tasks')
        gpus=[GPUDevice.model_validate(g) for g in payload['gpus']]
        if {g.gpu_uuid for g in gpus}!=self.known:raise ValueError('inventory_mismatch')
        for g in gpus:
            if g.node_id!=self.node_id or (g.monitor and g.monitor.source=='remote'):
                raise ValueError('invalid_local_monitor')
            if g.comfyui_url and urlsplit(g.comfyui_url).hostname not in self.allowed_hosts and urlsplit(g.comfyui_url).hostname!='mock.invalid':
                raise ValueError('endpoint_not_allowed_in_local_agent_config')
        monitor=self._monitor(gpus)
        self.journal.put('config',payload)
        self.gpus,self.monitor=gpus,monitor
        self.snapshot=[]

    async def command(self,kind,payload):
        command_id=payload['command_id']
        uuid.UUID(command_id)
        first=self.journal.command(command_id,{'kind':kind,**payload})
        if kind=='task.cancel':
            execution_id=self.journal.execution_id(payload)
            row=self.journal.execution(execution_id)
            if row and row['payload']['gpu_uuid']==payload['gpu_uuid']:
                self.journal.update(execution_id,cancel=1)
        elif kind=='task.run':
            execution_id=self.journal.accept(payload)
            row=self.journal.execution(execution_id)
            if row['state'] not in ('succeeded','failed','cancelled','rejected') and execution_id not in self.executing:
                current=(self.journal.get('config') or {}).get('revision',0)
                cap=workflow_capabilities(self.config).get(payload['workflow'])
                other=[e for e in self.journal.unfinished() if e!=execution_id and self.journal.execution(e)['payload']['gpu_uuid']==payload['gpu_uuid']]
                if not self.approved or not self.enabled or current!=payload['config_revision'] or other:
                    self.journal.event(execution_id,'rejected',stage='node_not_ready',retryable=True)
                elif not cap or cap['hash']!=payload['workflow_hash']:
                    self.journal.event(execution_id,'failed',stage='workflow_version_mismatch')
                elif payload['gpu_uuid'] not in {g.gpu_uuid for g in self.gpus}:
                    self.journal.event(execution_id,'failed',stage='gpu_not_registered')
                else:
                    self._start(execution_id)
        await self.send('command.received',{'command_id':command_id})

    def _start(self,execution_id):
        async def execute():
            try:
                await self.runner.execute(execution_id)
            finally:
                self.executing.pop(execution_id,None)
                self.snapshot=[]
                gpu=next((g for g in self.gpus if g.gpu_uuid==self.journal.execution(execution_id)['payload']['gpu_uuid']),None)
                if gpu:self.monitor._reset_idle(gpu.id)
        self.executing[execution_id]=asyncio.create_task(execute())

    async def session(self,url):
        if url.startswith('ws:') and not self.config.allow_insecure_lan:
            raise ValueError('Unencrypted LAN connection is disabled')
        async with connect(url,proxy=None,ping_interval=30,ping_timeout=30,open_timeout=10,max_size=MAX_MESSAGE_BYTES,compression=None) as connection:
            challenge=decode(await asyncio.wait_for(connection.recv(),10))
            pub=challenge['public_key']
            if fingerprint(pub)!=self.config.hub_fingerprint:raise ValueError('Hub identity mismatch')
            body=verify(pub,challenge)
            self.session_id=body['session_id']
            hello={'node_id':self.node_id,'boot_id':self.boot_id,'public_key':self.public_key,'name':self.config.name,
                   'platform':platform.system()+' '+platform.machine(),'capabilities':self.capabilities,
                   'nonce':body['nonce'],'gpus':[g.model_dump(mode='json') for g in self.gpus]}
            await connection.send(json.dumps(sign(self.key,{'version':1,'type':'node.hello','session_id':self.session_id,'payload':hello})))
            self.socket=connection
            self.hub_url=url
            self.outgoing,self.incoming=0,0
            heartbeat=asyncio.create_task(self.heartbeat_loop())
            events=asyncio.create_task(self.event_loop())
            try:
                async for raw in connection:
                    message=verify(pub,decode(raw))
                    if message.get('session_id')!=self.session_id or message.get('sequence',0)<=self.incoming:
                        raise ValueError('Stale hub message')
                    self.incoming=message['sequence']
                    kind,payload=message['type'],message['payload']
                    if kind=='node.authorization':
                        self.approved=bool(payload['approved'])
                        self.enabled=bool(payload.get('enabled',True)) and self.approved
                        if self.approved:
                            for execution_id in self.journal.unfinished():
                                if execution_id not in self.executing and self.journal.execution(execution_id)['state']!='uncertain':
                                    self._start(execution_id)
                    elif kind=='config.apply':
                        try:
                            self.apply_config(payload)
                            await self.send('config.applied',{'revision':payload['revision']})
                        except ValueError as error:
                            await self.send('config.rejected',{'revision':payload['revision'],'reason':str(error)[:100]})
                    elif kind in ('task.run','task.cancel'):
                        await self.command(kind,payload)
                    elif kind=='event.ack':
                        self.journal.acknowledge(payload['event_id'])
            finally:
                self.socket=None
                self.approved,self.enabled=False,False
                for task in (heartbeat,events):task.cancel()
                await asyncio.gather(heartbeat,events,return_exceptions=True)

    def http_proof(self,method,path,payload):
        packet=sign(self.key,{'node_id':self.node_id,'timestamp':time.time(),'request_id':str(uuid.uuid4()),
                              'method':method,'path':path,'payload':payload})
        return base64.b64encode(canonical_json(packet)).decode()

    async def upload(self,task,file,media_type,slot):
        file=Path(file)
        def checksum():
            with file.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()
        sha=await asyncio.to_thread(checksum)
        size=file.stat().st_size
        if size>1024**3:raise ValueError('Result exceeds 1 GiB limit')
        metadata={'task_id':task['task_id'],'allocation_version':task['allocation_version'],'slot':slot,
                  'filename':file.name,'media_type':media_type,'sha256':sha,'size':size}
        while True:
            if not self.hub_url or not self.approved:
                await asyncio.sleep(2);continue
            url=urlsplit(self.hub_url)
            base=('https' if url.scheme=='wss' else 'http')+'://'+url.netloc
            try:
                async with httpx.AsyncClient(base_url=base,timeout=60,trust_env=False,follow_redirects=False) as client:
                    path='/api/gpu/agents/artifacts/reserve'
                    response=await client.post(path,json=metadata,headers={'X-Kaka-Proof':self.http_proof('POST',path,metadata)})
                    response.raise_for_status()
                    artifact_id=response.json()['id']
                    path='/api/gpu/agents/artifacts/'+artifact_id
                    async def chunks():
                        with file.open('rb') as stream:
                            while True:
                                chunk=await asyncio.to_thread(stream.read,1024*1024)
                                if not chunk:break
                                yield chunk
                    response=await client.put(path,content=chunks(),headers={'X-Kaka-Proof':self.http_proof('PUT',path,{'sha256':sha,'size':size}),
                        'Content-Length':str(size),'Content-Type':'application/octet-stream'})
                    response.raise_for_status()
                    return {'id':artifact_id,'filename':file.name,'media_type':media_type,'sha256':sha,'size':size,
                            'download_url':'/api/gpu/artifacts/'+artifact_id+'/content'}
            except httpx.HTTPStatusError as error:
                if error.response.status_code in (400,409,413,422):raise ValueError('Result rejected')
            except httpx.HTTPError:
                pass
            await asyncio.sleep(5)

    async def run(self):
        sample=asyncio.create_task(self.sample_loop())
        if self.config.discovery:
            from .discovery import Finder
            try:self.finder=await asyncio.to_thread(Finder,self.config.hub_fingerprint)
            except Exception:log.warning('Discovery unavailable; explicit server URL remains usable')
        delay=1
        try:
            while not self.stop_event.is_set():
                urls=([self.config.server_url] if self.config.server_url else []) + (self.finder.candidates() if self.finder else [])
                for url in dict.fromkeys(urls):
                    try:
                        await self.session(url)
                        delay=1
                    except asyncio.CancelledError:raise
                    except Exception as error:log.warning('Hub connection interrupted; reconnecting (%s)',type(error).__name__)
                    if self.stop_event.is_set():break
                await asyncio.sleep(delay+random.uniform(0,.3*delay))
                delay=min(30,delay*2)
        finally:
            sample.cancel()
            for task in list(self.executing.values()):task.cancel()
            await asyncio.gather(sample,*list(self.executing.values()),return_exceptions=True)
            if self.finder:await asyncio.to_thread(self.finder.close)
