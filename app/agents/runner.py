"""Registered local workflows only. An ambiguous Comfy submission is never blindly repeated."""
import asyncio
import hashlib
import json
from pathlib import Path
import time

import httpx

from app.storage import canonical_json, MEDIA_EXTENSIONS

MOCK_HASH=hashlib.sha256(b'kaka-mock-v1').hexdigest()


class UncertainExecution(Exception):
    pass


def workflow_capabilities(config):
    result={'mock-v1':{'hash':MOCK_HASH,'type':'mock'}} if config.mock_enabled else {}
    for name,value in config.workflows.items():
        if not 1<=len(name)<=80 or name=='mock-v1':raise ValueError('Invalid workflow ID')
        raw=Path(value['file']).read_bytes()
        json.loads(raw)
        # Bind execution code, mappings and workflow to the same advertised version.
        result[name]={'hash':hashlib.sha256(raw+canonical_json(value)).hexdigest(),'type':'comfyui'}
    return result


class Runner:
    def __init__(self,agent):
        self.agent=agent
        self.journal=agent.journal

    async def execute(self,execution_id):
        row=self.journal.execution(execution_id)
        p=row['payload']
        gpu=next(g for g in self.agent.gpus if g.gpu_uuid==p['gpu_uuid'])
        if row['state'] in ('received','accepted'):
            snapshot=await asyncio.to_thread(self.agent.monitor.inspect,gpu)
            if not self.agent.approved or not self.agent.enabled or not snapshot.get('dispatch_eligible'):
                self.journal.event(execution_id,'rejected',stage='gpu_not_idle',retryable=True)
                return
            self.journal.event(execution_id,'accepted')
        try:
            if p['workflow']=='mock-v1':
                await self.mock(execution_id)
            else:
                await self.comfy(execution_id,gpu)
        except UncertainExecution:
            self.journal.event(execution_id,'uncertain',stage='submission_or_execution_requires_reconciliation')
        except asyncio.CancelledError:
            # Process shutdown does not claim cancellation; the journal restores ownership.
            raise
        except Exception:
            # No raw URL/response/prompt diagnostics in control messages.
            self.journal.event(execution_id,'failed',stage='registered_workflow_failed')

    async def mock(self,execution_id):
        row=self.journal.execution(execution_id)
        p=row['payload'];params=p['parameters']
        duration=float(params.get('duration_seconds',1))
        if not 0<=duration<=300:raise ValueError('Invalid mock duration')
        deadline=row['result'].get('ready_at') or time.time()+duration
        self.journal.update(execution_id,result={'ready_at':deadline})
        if row['state'] not in ('collecting','uncertain'):
            self.journal.event(execution_id,'running',stage='mock_running')
        while time.time()<deadline:
            if self.journal.execution(execution_id)['cancel']:
                self.journal.event(execution_id,'cancelled');return
            await asyncio.sleep(.1)
        if params.get('fail'):
            self.journal.event(execution_id,'failed',stage='mock_requested_failure');return
        if self.journal.execution(execution_id)['cancel']:
            self.journal.event(execution_id,'cancelled');return
        output=self.agent.config.state_dir/'results'/execution_id.replace(':','-')/'mock-result.json'
        output.parent.mkdir(parents=True,exist_ok=True)
        content=canonical_json({'mock':True,'task_id':p['task_id'],'gpu_uuid':p['gpu_uuid'],
                                'allocation_version':p['allocation_version'],'prompt':str(params.get('prompt',''))[:4000]})
        from app.storage import LocalStorage
        LocalStorage(output.parent).put_once(output.name,content)
        self.journal.event(execution_id,'collecting',stage='uploading_mock_result')
        artifact=await self.agent.upload(p,output,'application/json','result')
        self.journal.event(execution_id,'succeeded',result={'mock':True,'artifacts':[artifact]})

    async def comfy(self,execution_id,gpu):
        row=self.journal.execution(execution_id);p=row['payload']
        definition=self.agent.config.workflows[p['workflow']]
        workflow=json.loads(Path(definition['file']).read_text(encoding='utf-8-sig'))
        bindings=definition.get('bindings',{})
        if set(p['parameters'])-set(bindings):raise ValueError('Unknown parameter')
        for name,value in p['parameters'].items():
            binding=bindings[name]
            expected=binding.get('type','string')
            if expected not in ('string','integer','number'):raise ValueError('Unsupported binding type')
            if expected=='string' and (not isinstance(value,str) or len(value)>binding.get('max_length',4000)):
                raise ValueError('Invalid text input')
            if expected in ('integer','number'):
                if isinstance(value,bool) or not isinstance(value,(int,float)) or (expected=='integer' and not isinstance(value,int)):
                    raise ValueError('Invalid numeric input')
                if not binding.get('minimum',-1e12)<=value<=binding.get('maximum',1e12):raise ValueError('Parameter out of range')
            workflow[str(binding['node'])]['inputs'][binding['input']]=value
        base=gpu.comfyui_url.rstrip('/')
        async with httpx.AsyncClient(base_url=base,timeout=10,trust_env=False,follow_redirects=False) as client:
            prompt_id=row['prompt_id']
            if not prompt_id:
                if row['state'] in ('submitting','uncertain'):
                    raise UncertainExecution()
                if row['cancel']:
                    self.journal.event(execution_id,'cancelled');return
                self.journal.update(execution_id,state='submitting')
                try:
                    response=await client.post('/prompt',json={'prompt':workflow,'client_id':p['task_id']})
                    if response.status_code==400:
                        response.raise_for_status()
                    response.raise_for_status()
                    prompt_id=response.json()['prompt_id']
                except httpx.HTTPStatusError as error:
                    if error.response.status_code==400:raise
                    raise UncertainExecution()
                except Exception:
                    raise UncertainExecution()
                self.journal.update(execution_id,prompt_id=prompt_id,state='running')
                self.journal.event(execution_id,'running',stage='comfyui_running')
            while True:
                try:
                    response=await client.get('/history/'+str(prompt_id))
                    response.raise_for_status()
                    item=response.json().get(prompt_id)
                    if item:
                        status=item.get('status',{})
                        if status.get('status_str')=='error':
                            self.journal.event(execution_id,'failed',stage='comfyui_execution_error');return
                        if status.get('completed'):
                            break
                    if self.journal.execution(execution_id)['cancel']:
                        queue=(await client.get('/queue')).json()
                        running=queue.get('queue_running',[])
                        pending=queue.get('queue_pending',[])
                        if any(len(v)>1 and v[1]==prompt_id for v in pending):
                            (await client.post('/queue',json={'delete':[prompt_id]})).raise_for_status()
                        elif len(running)==1 and running[0][1]==prompt_id:
                            (await client.post('/interrupt')).raise_for_status()
                        else:
                            # Missing from queue alone is NOT proof the workflow stopped.
                            raise UncertainExecution()
                        await asyncio.sleep(1)
                        check=(await client.get('/queue')).json()
                        if any(len(v)>1 and v[1]==prompt_id for v in check.get('queue_running',[])+check.get('queue_pending',[])):
                            continue
                        self.journal.event(execution_id,'cancelled');return
                except (httpx.HTTPError,ValueError):
                    await asyncio.sleep(5)
                    continue
                await asyncio.sleep(2)
            self.journal.event(execution_id,'collecting',stage='uploading_comfyui_outputs')
            root=Path(definition['output_root']).resolve()
            artifacts=[]
            media_by_ext={'.'+ext:media for media,ext in MEDIA_EXTENSIONS.items()}
            for output in item.get('outputs',{}).values():
                for values in output.values():
                    if not isinstance(values,list):continue
                    for value in values:
                        if not isinstance(value,dict) or not value.get('filename') or value.get('type','output')!='output':continue
                        file=(root/str(value.get('subfolder',''))/value['filename']).resolve()
                        if not file.is_relative_to(root) or not file.is_file():raise ValueError('Output path unavailable')
                        media=media_by_ext.get(file.suffix.lower())
                        if not media:continue
                        artifacts.append(await self.agent.upload(p,file,media,'output-'+str(len(artifacts))))
            if not artifacts:raise ValueError('No supported output files')
            if definition.get('release_models_after'):
                (await client.post('/free',json={'unload_models':True,'free_memory':True})).raise_for_status()
            self.journal.event(execution_id,'succeeded',result={'mock':False,'artifacts':artifacts})
