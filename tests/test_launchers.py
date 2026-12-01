import argparse
import asyncio
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app import filelock,launcher
from app.agents.hub import AgentHub


def test_portal_layout_and_missing_source(tmp_path):
    portal=tmp_path/'console with spaces'
    (portal/'backend').mkdir(parents=True)
    (portal/'dist').mkdir()
    (portal/'backend/main.py').touch();(portal/'dist/gpu.html').touch()
    assert launcher.resolve_portal(str(portal))==portal
    with pytest.raises(RuntimeError):launcher.resolve_portal(str(tmp_path/'missing'))


def test_bind_failure_never_terminates_unknown_service(monkeypatch):
    class Socket:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def setsockopt(self,*args):pass
        def bind(self,*args):raise OSError('occupied')
    monkeypatch.setattr(launcher.socket,'socket',lambda *args:Socket())
    class Opener:
        def open(self,*args,**kwargs):raise OSError('not Kaka')
    monkeypatch.setattr(launcher.urllib.request,'build_opener',lambda *args:Opener())
    with pytest.raises(RuntimeError,match='端口'):launcher.port_state('0.0.0.0',4175)


def test_existing_console_is_recognized(monkeypatch):
    class Socket:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def setsockopt(self,*args):pass
        def bind(self,*args):raise OSError('occupied')
    monkeypatch.setattr(launcher.socket,'socket',lambda *args:Socket())
    class Reply:
        def __init__(self,body):self.body=body
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,*args):return self.body
    class Opener:
        def open(self,url,**kwargs):return Reply(b'{"status":"ok"}' if url.endswith('/api/health') else b'<script src="/gpu.js"></script>')
    monkeypatch.setattr(launcher.urllib.request,'build_opener',lambda *args:Opener())
    assert launcher.port_state('0.0.0.0',4175)=='running'


def test_readonly_check_does_not_create_venv(tmp_path,monkeypatch):
    monkeypatch.setattr(launcher,'ROOT',tmp_path)
    args=SimpleNamespace(check=True,no_install=False)
    with pytest.raises(RuntimeError,match='缺少 .venv'):launcher.runtime(tmp_path/'start_agent.py',args)
    assert not (tmp_path/'.venv').exists()


def test_agent_missing_pairing_config_is_not_invented(tmp_path,monkeypatch):
    monkeypatch.setattr(launcher,'ROOT',tmp_path)
    with pytest.raises(RuntimeError,match='已配对'):launcher.agent(SimpleNamespace(config=None,check=True))
    assert not list(tmp_path.iterdir())


def test_lock_excludes_another_process_and_is_released(tmp_path):
    if os.name=='nt':pytest.skip('Native POSIX process test; Windows API tested separately')
    path=tmp_path/'process.lock'
    child='from app.filelock import exclusive_lock\nimport sys\nwith exclusive_lock(sys.argv[1],timeout=0):pass'
    with filelock.exclusive_lock(path):
        result=subprocess.run([sys.executable,'-c',child,str(path)],capture_output=True)
        assert result.returncode!=0
    assert subprocess.run([sys.executable,'-c',child,str(path)],capture_output=True).returncode==0


def test_windows_lock_releases_on_exception(tmp_path,monkeypatch):
    calls=[]
    api=SimpleNamespace(LK_NBLCK=2,LK_UNLCK=0,locking=lambda fd,kind,size:calls.append((kind,size)))
    monkeypatch.setitem(sys.modules,'msvcrt',api)
    monkeypatch.setattr(filelock,'os',SimpleNamespace(name='nt',SEEK_END=os.SEEK_END))
    with pytest.raises(ValueError):
        with filelock.exclusive_lock(tmp_path/'windows.lock'):raise ValueError('body failed')
    assert calls==[(2,1),(0,1)]


def test_windows_lock_busy_never_unlocks_another_owner(tmp_path,monkeypatch):
    def lock(fd,kind,size):
        assert kind==2
        raise OSError(errno.EACCES,'busy')
    monkeypatch.setitem(sys.modules,'msvcrt',SimpleNamespace(LK_NBLCK=2,LK_UNLCK=0,locking=lock))
    monkeypatch.setattr(filelock,'os',SimpleNamespace(name='nt',SEEK_END=os.SEEK_END))
    with pytest.raises(BlockingIOError):
        with filelock.exclusive_lock(tmp_path/'windows.lock',timeout=0):pytest.fail('lock acquired')


def test_hub_database_cannot_have_two_live_centers(tmp_path):
    first=AgentHub(tmp_path,advertise=False);second=AgentHub(tmp_path,advertise=False)
    async def run():
        await first.start()
        try:
            with pytest.raises(BlockingIOError):await second.start()
        finally:await first.close()
        await second.start();await second.close()
    asyncio.run(run())


@pytest.mark.parametrize('host,url',[('0.0.0.0','http://127.0.0.1:4175'),('::','http://[::1]:4175'),('192.168.1.2','http://192.168.1.2:4175')])
def test_console_url_matches_bind_address(host,url):
    assert launcher.console_url(host,4175)==url
