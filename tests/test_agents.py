import asyncio
import base64
from contextlib import asynccontextmanager
import json
from pathlib import Path
import time
import uuid

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.agents.client import Agent
from app.agents.config import AgentConfig
from app.agents.hub import AgentHub
from app.agents.journal import Journal
from app.agents.protocol import fingerprint, identity, public, sign, verify
from app.agents.runner import MOCK_HASH
from app.agents.store import Command, Device, Node, NodeArtifact, Task
from app.config import GPUDevice


@pytest.fixture
def hub(tmp_path):
    hub=AgentHub(tmp_path/'hub',advertise=False)
    yield hub
    hub.store.engine.dispose()


def gpu(node_id='computer-a',uuid_='GPU-MOCK-A'):
    return GPUDevice(id='gpu-a',node_id=node_id,gpu_uuid=uuid_,mode='shared',comfyui_url='http://mock.invalid:8188',
                     monitor={'source':'mock'},shared_policy={'idle_seconds':0})


def enroll(hub,tmp_path,uuid_='GPU-MOCK-A'):
    key=identity(tmp_path/(str(uuid.uuid4())+'.key'))
    node_id=str(uuid.uuid4())
    hello={'node_id':node_id,'name':'Mock node','public_key':public(key),'boot_id':str(uuid.uuid4()),'platform':'Test OS',
           'capabilities':{'mock_enabled':True,'workflows':{'mock-v1':{'hash':MOCK_HASH,'type':'mock'}}},'gpus':[gpu(uuid_=uuid_).model_dump(mode='json')]}
    hub.store.register(hello)
    return node_id,key,hello


def ready(hub,node_id):
    hub.store.approve(node_id)
    with hub.store.sessions.begin() as s:
        node=s.get(Node,node_id)
        node.applied_revision=node.revision
        node.last_seen=time.time()
        config=node.config[0]
    hub.channels[node_id]=object()
    hub.receive(node_id,'node.snapshot',{'applied_revision':1,'active_tasks':[], 'gpus':[{
        'gpu_uuid':config['gpu_uuid'],'id':config['id'],'mode':config['mode'],'status':'idle','dispatch_eligible':True,
        'observed_at':time.time(),'idle_for_seconds':60,'hardware':{'gpu_uuid':config['gpu_uuid'],'status':'online',
        'observed_at':time.time(),'mock':True,'utilization_percent':0,'memory_total_mib':24576,'memory_used_mib':0},'queue':{'running':0,'pending':0}}]})


def test_identity_and_journal_survive_restart(tmp_path):
    path=tmp_path/'node.key'
    assert public(identity(path))==public(identity(path))
    a=Journal(tmp_path/'journal.sqlite');b=Journal(tmp_path/'journal.sqlite')
    assert a.get('node_id')==b.get('node_id')
    payload={'task_id':str(uuid.uuid4()),'allocation_version':1,'gpu_uuid':'GPU-A'}
    command=str(uuid.uuid4())
    assert a.command(command,payload)
    assert not b.command(command,payload)
    with pytest.raises(ValueError):b.command(command,{**payload,'allocation_version':2})
    execution=a.accept(payload)
    event=a.event(execution,'running')
    assert b.unfinished()==[execution]
    assert b.pending()[0]['event_id']==event['event_id']
    b.acknowledge(event['event_id'])
    assert not a.pending()


def test_signature_tamper_rejected(tmp_path):
    key=identity(tmp_path/'key')
    packet=sign(key,{'type':'task.run','payload':{'gpu':'A'}})
    assert verify(public(key),packet)['type']=='task.run'
    packet['payload']['gpu']='B'
    with pytest.raises(Exception):verify(public(key),packet)


def test_registration_is_pending_and_uuid_cannot_be_stolen(hub,tmp_path):
    node,key,hello=enroll(hub,tmp_path)
    assert hub.store.nodes()[0]['state']=='pending'
    hub.create_task('mock-v1',{})
    hub.allocate()
    assert hub.store.tasks()[0]['status']=='queued'
    with pytest.raises(ValueError):enroll(hub,tmp_path)
    with pytest.raises(ValueError):hub.store.register({**hello,'public_key':public(identity(tmp_path/'other.key'))})


def test_atomic_gpu_reservation_and_idempotent_task_submission(hub,tmp_path):
    node,_,_=enroll(hub,tmp_path);ready(hub,node)
    first=hub.create_task('mock-v1',{},request_key='one-request')
    assert hub.create_task('mock-v1',{},request_key='one-request')==first
    with pytest.raises(ValueError):hub.create_task('mock-v1',{'different':True},request_key='one-request')
    second=hub.create_task('mock-v1',{})
    hub.allocate();hub.allocate()
    rows={r['id']:r for r in hub.store.tasks()}
    assert rows[first]['status']=='assigned'
    assert rows[second]['status']=='queued'
    with hub.store.sessions() as s:
        assert s.get(Device,'GPU-MOCK-A').task_id==first
        assert len(s.scalars(select(Command)).all())==1


def test_offline_or_stale_sample_never_releases_running_gpu(hub,tmp_path):
    node,_,_=enroll(hub,tmp_path);ready(hub,node)
    task=hub.create_task('mock-v1',{});hub.allocate()
    hub.channels.clear()
    with hub.store.sessions.begin() as s:s.get(Node,node).last_seen=time.time()-200
    assert hub.store.nodes()[0]['state']=='offline'
    assert hub.store.snapshots()[0]['dispatch_eligible'] is False
    with hub.store.sessions() as s:assert s.get(Device,'GPU-MOCK-A').task_id==task


def test_task_execution_version_is_not_the_gpu_lifetime_counter(hub,tmp_path):
    node,_,_=enroll(hub,tmp_path);ready(hub,node)
    with hub.store.sessions.begin() as s:s.get(Device,'GPU-MOCK-A').allocation_version=99
    task=hub.create_task('mock-v1',{});hub.allocate()
    with hub.store.sessions() as s:
        command=s.scalar(select(Command))
        assert command.payload['allocation_version']==s.get(Task,task).allocation_version==1
        assert s.get(Device,'GPU-MOCK-A').allocation_version==100


def test_node_configuration_requires_version_and_ack(hub,tmp_path):
    node,_,_=enroll(hub,tmp_path);ready(hub,node)
    configuration=hub.store.nodes(hub.channels)[0]['gpus']
    configuration[0]['enabled']=False
    assert hub.store.configure(node,1,[GPUDevice.model_validate(c) for c in configuration],True)==2
    with pytest.raises(ValueError):hub.store.configure(node,1,[GPUDevice.model_validate(c) for c in configuration],True)
    assert not hub.store.snapshots(hub.channels)[0]['dispatch_eligible']
    hub.receive(node,'config.applied',{'revision':1})
    assert hub.store.nodes(hub.channels)[0]['applied_revision']==1
    hub.receive(node,'config.applied',{'revision':2})
    assert hub.store.nodes(hub.channels)[0]['applied_revision']==2


def test_rejected_busy_task_requeues_with_new_execution_version(hub,tmp_path):
    node,_,_=enroll(hub,tmp_path);ready(hub,node)
    task=hub.create_task('mock-v1',{});hub.allocate()
    p={'event_id':str(uuid.uuid4()),'task_id':task,'allocation_version':1,'state':'rejected','retryable':True}
    hub.receive(node,'task.event',p)
    assert hub.store.tasks()[0]['status']=='queued'
    ready(hub,node);hub.allocate()
    assert hub.store.tasks()[0]['allocation_version']==2
    with pytest.raises(ValueError):hub.receive(node,'task.event',{**p,'event_id':str(uuid.uuid4()),'state':'running'})


def test_unverified_result_cannot_complete_task(hub,tmp_path):
    node,_,_=enroll(hub,tmp_path);ready(hub,node)
    task=hub.create_task('mock-v1',{});hub.allocate()
    with pytest.raises(ValueError):hub.receive(node,'task.event',{'event_id':str(uuid.uuid4()),'task_id':task,
        'allocation_version':1,'state':'succeeded','result':{'artifacts':[]}})
    assert hub.store.tasks()[0]['status']=='assigned'


def test_pending_or_wrong_node_cannot_upload(hub,tmp_path):
    node,key,_=enroll(hub,tmp_path)
    path='/api/gpu/agents/artifacts/reserve'
    proof=sign(key,{'node_id':node,'path':path,'method':'POST','timestamp':time.time(),'payload':{}})
    encoded=base64.b64encode(json.dumps(proof).encode()).decode()
    with pytest.raises(Exception):hub.authenticate_http(encoded,path,'POST')
    hub.store.approve(node)
    assert hub.authenticate_http(encoded,path,'POST')['node_id']==node
    with pytest.raises(Exception):hub.authenticate_http(encoded,path,'PUT')


def test_agent_config_defaults_and_local_endpoint_guard(hub,tmp_path):
    config=AgentConfig(name='Test',state_dir=tmp_path/'agent',server_url='ws://127.0.0.1:4175/api/gpu/agents/ws',
        hub_fingerprint=hub.fingerprint,allow_insecure_lan=True,discovery=False,mock_enabled=True,gpus=[gpu()])
    assert (config.heartbeat_seconds,config.sample_seconds,config.report_seconds)==(15,5,15)
    agent=Agent(config)
    g=gpu(agent.node_id).model_dump(mode='json')
    agent.apply_config({'revision':1,'gpus':[g],'enabled':True})
    g['comfyui_url']='http://unexpected-host:8188'
    with pytest.raises(ValueError):agent.apply_config({'revision':2,'gpus':[g],'enabled':True})


def test_websocket_proof_of_possession_and_pending_registration(hub,tmp_path):
    app=FastAPI()
    @app.websocket('/ws')
    async def socket(ws:WebSocket):await hub.connect(ws)
    key=identity(tmp_path/'client.key')
    with TestClient(app) as client:
        with client.websocket_connect('/ws') as ws:
            challenge=ws.receive_json()
            assert fingerprint(challenge['public_key'])==hub.fingerprint
            verify(challenge['public_key'],challenge)
            node_id=str(uuid.uuid4())
            hello={'node_id':node_id,'boot_id':str(uuid.uuid4()),'name':'Socket test','public_key':public(key),'platform':'Test',
                   'nonce':challenge['nonce'],'capabilities':{},'gpus':[]}
            ws.send_json(sign(key,{'version':1,'type':'node.hello','session_id':challenge['session_id'],'payload':hello}))
            welcome=ws.receive_json();authorization=ws.receive_json()
            assert verify(hub.public_key,welcome)['type']=='node.welcome'
            assert authorization['payload']['approved'] is False
            assert hub.store.nodes()[0]['state']=='pending'
            packet=sign(key,{'version':1,'type':'node.heartbeat','session_id':challenge['session_id'],'sequence':1,'payload':{'gpus':[]}})
            ws.send_json(packet)
            # Replaying the same session sequence closes the connection.
            ws.send_json(packet)
            with pytest.raises(WebSocketDisconnect):ws.receive_json()
