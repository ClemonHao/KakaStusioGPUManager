"""Isolated real HTTP/WebSocket smoke test. Never uses the production portal database."""
import asyncio
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import uuid

import httpx
import yaml

ROOT=Path(__file__).resolve().parents[1]
PORTAL=Path(os.getenv('KAKA_BACKEND_ROOT',str(ROOT.parent)))
sys.path.insert(0,str(PORTAL))


async def smoke(directory):
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    engine=directory/'engine';engine.mkdir()
    (engine/'config').mkdir()
    (engine/'config/local.yaml').write_text(yaml.safe_dump({'clients':[{'id':'test','token_file':'not-used'}],'mock_api_enabled':True}))
    environment=dict(os.environ,KAKA_DB_PATH=str(directory/'portal.sqlite'),KAKA_GPU_CONFIG=str(engine/'config/local.yaml'),
        KAKA_EXECUTOR_ROOT=str(engine),KAKA_GPU_STATE_DIR=str(engine/'.runtime/hub'),KAKA_SURFACE='gpu',KAKA_AGENT_DISCOVERY='0',
        PYTHONPATH=str(ROOT)+os.pathsep+str(PORTAL))
    os.environ['KAKA_DB_PATH']=environment['KAKA_DB_PATH']
    from backend.database import initialize,db,now,password_hash
    initialize()
    password='Isolated-agent-smoke-2026'
    with db(write=True) as c:
        c.execute('INSERT INTO users(id,username,display_name,password_hash,status,role,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',
            ('smoke-admin','smoke_admin','Smoke admin',password_hash(password),'active','admin',now(),now()))
    log=(directory/'server.log').open('w')
    def start():
        return subprocess.Popen([sys.executable,'-m','uvicorn','backend.main:app','--host','127.0.0.1','--port',str(port),
            '--no-access-log','--ws-ping-interval','30','--ws-ping-timeout','30'],cwd=PORTAL,env=environment,stdout=log,stderr=log)
    server=start()
    runners=[]
    from app.agents.client import Agent
    from app.agents.config import AgentConfig
    from app.config import GPUDevice
    async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}',trust_env=False,timeout=10) as http:
        async def wait(call,check,seconds=45):
            deadline=asyncio.get_running_loop().time()+seconds
            while asyncio.get_running_loop().time()<deadline:
                try:
                    value=await call()
                    if check(value):return value
                except httpx.HTTPError:pass
                await asyncio.sleep(.15)
            raise TimeoutError('Agent smoke condition not reached')
        async def get(path):
            response=await http.get(path);response.raise_for_status();return response.json()
        try:
            await wait(lambda:get('/api/health'),lambda d:d['status']=='ok')
            response=await http.post('/api/auth/login',json={'username':'smoke_admin','password':password})
            response.raise_for_status();csrf={'X-CSRF-Token':response.json()['csrf_token']}
            hub=await get('/api/gpu/hub')
            agents=[]
            for index in range(2):
                config=AgentConfig(name=f'Mock agent {index+1}',state_dir=directory/f'agent-{index}',
                    server_url=f'ws://127.0.0.1:{port}/api/gpu/agents/ws',hub_fingerprint=hub['fingerprint'],
                    discovery=False,allow_insecure_lan=True,mock_enabled=True,heartbeat_seconds=.5,sample_seconds=.2,report_seconds=.5,
                    gpus=[GPUDevice(id=f'gpu-{index}',node_id=f'computer-{index}',gpu_uuid=f'GPU-SMOKE-{index}',mode='shared',
                        comfyui_url='http://mock.invalid:8188',monitor={'source':'mock'},shared_policy={'idle_seconds':0})])
                agent=Agent(config);agents.append(agent);runners.append(asyncio.create_task(agent.run()))
            nodes=await wait(lambda:get('/api/gpu/nodes'),lambda d:len(d['items'])==2)
            assert all(n['state']=='pending' for n in nodes['items'])
            for n in nodes['items']:
                response=await http.post('/api/gpu/nodes/'+n['id']+'/approval',json={'approved':True},headers=csrf)
                response.raise_for_status()
            await wait(lambda:get('/api/gpu/status'),lambda d:len(d['items'])==2 and all(s.get('dispatch_eligible') for s in d['items']))
            created=[]
            for agent in agents:
                body={'workflow':'mock-v1','parameters':{'prompt':'Socket smoke','duration_seconds':.2},'node_id':agent.node_id,'idempotency_key':str(uuid.uuid4())}
                response=await http.post('/api/gpu/tasks',json=body,headers=csrf);response.raise_for_status()
                task_id=response.json()['id'];created.append(task_id)
                duplicate=await http.post('/api/gpu/tasks',json=body,headers=csrf)
                assert duplicate.json()['id']==task_id
            tasks=await wait(lambda:get('/api/gpu/tasks'),lambda d:sum(t['status']=='succeeded' for t in d['items'])==2)
            assert {t['node_id'] for t in tasks['items']}=={a.node_id for a in agents}
            for task in tasks['items']:
                artifact=task['result']['artifacts'][0]
                result=await http.get(artifact['download_url']);result.raise_for_status()
                assert hashlib.sha256(result.content).hexdigest()==artifact['sha256']
                assert result.json()['mock'] is True
            # Restart the hub DURING an accepted task; it must reconcile, not re-generate.
            response=await http.post('/api/gpu/tasks',headers=csrf,json={'workflow':'mock-v1','parameters':{'duration_seconds':4},
                'node_id':agents[0].node_id,'idempotency_key':str(uuid.uuid4())})
            response.raise_for_status();recovered=response.json()['id']
            await wait(lambda:get('/api/gpu/tasks'),lambda d:any(t['id']==recovered and t['status']=='running' for t in d['items']))
            server.terminate();await asyncio.to_thread(server.wait,10)
            server=start()
            await wait(lambda:get('/api/health'),lambda d:d['status']=='ok')
            tasks=await wait(lambda:get('/api/gpu/tasks'),lambda d:any(t['id']==recovered and t['status']=='succeeded' for t in d['items']),60)
            item=next(t for t in tasks['items'] if t['id']==recovered)
            assert item['allocation_version']==1
            response=await http.post('/api/gpu/tasks',headers=csrf,json={'workflow':'mock-v1','parameters':{'duration_seconds':20},
                'node_id':agents[0].node_id,'idempotency_key':str(uuid.uuid4())})
            response.raise_for_status();cancelled=response.json()['id']
            await wait(lambda:get('/api/gpu/tasks'),lambda d:any(t['id']==cancelled and t['status']=='running' for t in d['items']))
            response=await http.post('/api/gpu/tasks/'+cancelled+'/cancel',headers=csrf);response.raise_for_status()
            await wait(lambda:get('/api/gpu/tasks'),lambda d:any(t['id']==cancelled and t['status']=='cancelled' for t in d['items']))
            print('PASS: 2 signed agents, approval, config ACK, GPU allocation, duplicate submission, verified artifacts, hub restart recovery and running-task cancellation')
        finally:
            for runner in runners:runner.cancel()
            await asyncio.gather(*runners,return_exceptions=True)
            if server.poll() is None:
                server.terminate();await asyncio.to_thread(server.wait,10)
            log.close()


if __name__=='__main__':
    with tempfile.TemporaryDirectory(prefix='kaka-agent-smoke-') as folder:
        try:asyncio.run(smoke(Path(folder)))
        except Exception:
            path=Path(folder)/'server.log'
            if path.exists():print(path.read_text()[-10000:])
            raise
