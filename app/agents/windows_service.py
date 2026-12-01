"""Windows SCM host, imported only by the Windows service installation command."""
import asyncio
import sys
import winreg

import win32service
import win32serviceutil

from .client import Agent
from .config import AgentConfig
from .cli import instance_lock,logging_setup

NAME='KakaStudioGpuAgent'


class KakaAgentService(win32serviceutil.ServiceFramework):
    _svc_name_=NAME
    _svc_display_name_='Kaka Studio GPU Agent'
    _svc_description_='Persistent Kaka GPU discovery, monitoring and registered workflow execution.'

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        if getattr(self,'loop',None) and getattr(self,'task',None):
            self.loop.call_soon_threadsafe(self.task.cancel)

    def SvcDoRun(self):
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,rf'SYSTEM\CurrentControlSet\Services\{NAME}\Parameters') as key:
            path=winreg.QueryValueEx(key,'Config')[0]
        config=AgentConfig.load(path)
        logging_setup(config.state_dir)
        self.loop=asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        with instance_lock(config.state_dir):
            self.task=self.loop.create_task(Agent(config).run())
            try:self.loop.run_until_complete(self.task)
            except asyncio.CancelledError:pass
            finally:self.loop.close()


def main():
    config=None
    if '--config' in sys.argv:
        index=sys.argv.index('--config')
        config=sys.argv[index+1]
        del sys.argv[index:index+2]
    installing='install' in sys.argv
    win32serviceutil.HandleCommandLine(KakaAgentService)
    if installing:
        if not config:raise ValueError('Installation requires --config')
        with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE,rf'SYSTEM\CurrentControlSet\Services\{NAME}\Parameters') as key:
            winreg.SetValueEx(key,'Config',0,winreg.REG_SZ,config)


if __name__=='__main__':main()
