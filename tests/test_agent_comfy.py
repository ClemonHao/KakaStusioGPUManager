"""Exercise the real Comfy adapter against its HTTP protocol without GPU hardware."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.agents.journal import Journal
from app.agents.runner import Runner, UncertainExecution
from app.config import GPUDevice


def fixture(tmp_path):
    workflow=tmp_path/'workflow.json'
    workflow.write_text(json.dumps({'6':{'inputs':{'text':'original'}}}))
    journal=Journal(tmp_path/'journal.sqlite')
    execution=journal.accept({'task_id':'task-1','allocation_version':1,'gpu_uuid':'GPU-A','workflow':'h3',
                              'parameters':{'prompt':'test prompt'}})
    journal.update(execution,state='accepted')
    config=SimpleNamespace(workflows={'h3':{'file':str(workflow),'output_root':str(tmp_path),
        'bindings':{'prompt':{'node':'6','input':'text','type':'string'}}}})
    async def upload(payload,file,media,slot):
        assert file.read_bytes()==b'video-output'
        assert media=='video/mp4'
        return {'id':'verified-artifact'}
    agent=SimpleNamespace(config=config,journal=journal,upload=upload)
    gpu=GPUDevice(id='gpu-a',node_id='node-a',gpu_uuid='GPU-A',mode='comfyui',comfyui_url='http://127.0.0.1:8188')
    return Runner(agent),execution,gpu


def test_registered_comfy_submit_collect_and_resume_without_resubmit(tmp_path,monkeypatch):
    runner,execution,gpu=fixture(tmp_path)
    (tmp_path/'result.mp4').write_bytes(b'video-output')
    posts=[]
    def handle(request):
        if request.url.path=='/prompt':
            posts.append(request)
            assert json.loads(request.content)['prompt']['6']['inputs']['text']=='test prompt'
            return httpx.Response(200,json={'prompt_id':'prompt-1'})
        assert request.url.path=='/history/prompt-1'
        return httpx.Response(200,json={'prompt-1':{'status':{'completed':True},
            'outputs':{'9':{'gifs':[{'filename':'result.mp4','type':'output'}]}}}})
    real=httpx.AsyncClient
    monkeypatch.setattr('app.agents.runner.httpx.AsyncClient',lambda **kwargs:real(transport=httpx.MockTransport(handle),**kwargs))
    asyncio.run(runner.comfy(execution,gpu))
    assert runner.journal.execution(execution)['state']=='succeeded'
    assert runner.journal.pending()[-1]['result']['mock'] is False
    # Simulate restarting after prompt_id was persisted but before terminal event.
    runner.journal.update(execution,state='running')
    asyncio.run(runner.comfy(execution,gpu))
    assert len(posts)==1


def test_ambiguous_comfy_submission_is_held_and_never_retried(tmp_path,monkeypatch):
    runner,execution,gpu=fixture(tmp_path)
    posts=[]
    def handle(request):
        posts.append(request)
        raise httpx.ReadTimeout('response lost',request=request)
    real=httpx.AsyncClient
    monkeypatch.setattr('app.agents.runner.httpx.AsyncClient',lambda **kwargs:real(transport=httpx.MockTransport(handle),**kwargs))
    for _ in range(2):
        with pytest.raises(UncertainExecution):asyncio.run(runner.comfy(execution,gpu))
    assert len(posts)==1
    assert runner.journal.execution(execution)['state']=='submitting'
