"""Authenticated portal controls and the separately signed Agent transport."""
import asyncio
import json
import io
import zipfile
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field
import yaml

from app.agents.hub import AgentHub
from app.agents.store import Node, NodeArtifact
from app.config import GPUDevice


class NodeConfigChange(BaseModel):
    model_config=ConfigDict(extra='forbid')
    revision:int=Field(ge=1)
    enabled:bool=True
    gpus:list[GPUDevice]=Field(max_length=32)


class Approval(BaseModel):
    model_config=ConfigDict(extra='forbid')
    approved:bool=True


class TaskCreate(BaseModel):
    model_config=ConfigDict(extra='forbid',allow_inf_nan=False)
    workflow:str=Field(min_length=1,max_length=80)
    parameters:dict[str,Any]=Field(default_factory=dict,max_length=30)
    node_id:str|None=None
    gpu_uuid:str|None=None
    idempotency_key:str=Field(min_length=8,max_length=128)


def install_routes(app,current,hub:AgentHub,*,audit_event):
    def admin(user=Depends(current)):
        if user['role']!='admin' or 'system.manage' not in user['permissions']:
            raise HTTPException(403,'节点管理仅向系统管理员开放')
        return user

    def record(user,action,target):
        audit_event(user,action,target)

    @app.websocket('/api/gpu/agents/ws')
    async def socket(websocket:WebSocket):
        await hub.connect(websocket)

    @app.get('/api/gpu/hub')
    def info(_=Depends(admin)):
        return hub.info()

    @app.get('/api/gpu/agents/bootstrap')
    def bootstrap(_=Depends(admin)):
        content=yaml.safe_dump(hub.info()['agent_config'],allow_unicode=True,sort_keys=False)
        return Response(content,media_type='application/yaml',headers={'Content-Disposition':'attachment; filename="agent.yaml"'})

    @app.get('/api/gpu/agents/package')
    def package(_=Depends(admin)):
        root=Path(__file__).resolve().parents[1]
        # The checkout can be relocated through the same executor root used by the console.
        root=app.state.gpu_console.root if hasattr(app.state,'gpu_console') else root
        output=io.BytesIO()
        with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as archive:
            for path in (root/'app').rglob('*.py'):
                if '__pycache__' not in path.parts:
                    archive.write(path,Path('kaka-agent')/path.relative_to(root))
            for folder in ('gpu_console','web'):
                for path in (root/folder).rglob('*'):
                    if path.is_file() and '__pycache__' not in path.parts:
                        archive.write(path,Path('kaka-agent')/path.relative_to(root))
            for name in ('start_agent.py','pyproject.toml','requirements.lock','scripts/install-agent.py','scripts/install-agent.sh','scripts/install-agent.ps1','docs/AGENT_INSTALL.md','docs/ONE_CLICK_START.md'):
                path=root/name
                if path.is_file():archive.write(path,Path('kaka-agent')/name)
            archive.writestr('kaka-agent/agent.yaml',yaml.safe_dump(hub.info()['agent_config'],sort_keys=False,allow_unicode=True))
        return Response(output.getvalue(),media_type='application/zip',headers={'Content-Disposition':'attachment; filename="kaka-agent.zip"'})

    @app.get('/api/gpu/nodes')
    def nodes(_=Depends(admin)):
        return {'items':hub.store.nodes(hub.channels)}

    @app.post('/api/gpu/nodes/{node_id}/approval')
    def approve(node_id:str,data:Approval,user=Depends(admin)):
        try:hub.store.approve(node_id,data.approved)
        except KeyError:raise HTTPException(404,'节点不存在')
        record(user,'gpu.node_approved' if data.approved else 'gpu.node_revoked',node_id)
        return {'ok':True}

    @app.put('/api/gpu/nodes/{node_id}/config')
    def configure(node_id:str,data:NodeConfigChange,user=Depends(admin)):
        try:revision=hub.store.configure(node_id,data.revision,data.gpus,data.enabled)
        except ValueError as error:
            raise HTTPException(409 if 'changed' in str(error) else 422,str(error))
        record(user,'gpu.node_configured',node_id)
        return {'revision':revision,'status':'pending_application'}

    @app.get('/api/gpu/tasks')
    def tasks(_=Depends(admin)):
        return {'items':hub.store.tasks()}

    @app.post('/api/gpu/tasks',status_code=202)
    def create_task(data:TaskCreate,user=Depends(admin)):
        try:task_id=hub.create_task(data.workflow,data.parameters,data.node_id,data.gpu_uuid,data.idempotency_key)
        except ValueError as error:raise HTTPException(422,str(error))
        record(user,'gpu.task_created',task_id)
        return {'id':task_id,'status':'queued'}

    @app.post('/api/gpu/tasks/{task_id}/cancel')
    def cancel(task_id:str,user=Depends(admin)):
        try:hub.cancel(task_id)
        except KeyError:raise HTTPException(404,'任务不存在')
        record(user,'gpu.task_cancel_requested',task_id)
        return {'ok':True}

    @app.get('/api/gpu/artifacts/{artifact_id}/content')
    def download(artifact_id:str,_=Depends(admin)):
        with hub.store.sessions() as session:
            artifact=session.get(NodeArtifact,artifact_id)
            if not artifact or not artifact.ready:raise HTTPException(404,'结果未就绪')
            path=hub.files.path(artifact.storage_key)
            if not path.is_file():raise HTTPException(503,'结果文件暂不可用')
            return FileResponse(path,filename=artifact.filename,media_type=artifact.media_type,
                                headers={'X-Content-SHA256':artifact.sha256})

    @app.post('/api/gpu/agents/artifacts/reserve')
    async def reserve(request:Request):
        proof=hub.authenticate_http(request.headers.get('X-Kaka-Proof',''),request.url.path,'POST')
        body=await request.json()
        if body!=proof['payload']:raise HTTPException(401,'Signed metadata differs')
        try:artifact_id=await asyncio.to_thread(hub.reserve_artifact,proof)
        except (ValueError,KeyError,TypeError):raise HTTPException(422,'Invalid result reservation')
        return {'id':artifact_id}

    @app.put('/api/gpu/agents/artifacts/{artifact_id}')
    async def upload(artifact_id:str,request:Request):
        proof=hub.authenticate_http(request.headers.get('X-Kaka-Proof',''),request.url.path,'PUT')
        return await hub.upload(artifact_id,proof,request)
