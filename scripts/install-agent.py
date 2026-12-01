"""Install the already-prepared Agent as an OS service. No dependency download or remote shell."""
import argparse
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys

parser=argparse.ArgumentParser()
parser.add_argument('--config',required=True)
parser.add_argument('--system',action='store_true',help='macOS LaunchDaemon / Linux system service; requires administrator privileges')
args=parser.parse_args()
config=Path(args.config).resolve()
from app.agents.config import AgentConfig
settings=AgentConfig.load(config)
settings.state_dir.mkdir(parents=True,exist_ok=True)
command=[sys.executable,'-m','app.agents.cli','run','--config',str(config)]

if sys.platform=='darwin':
    label='com.kaka-studio.agent'
    folder=Path('/Library/LaunchDaemons') if args.system else Path.home()/'Library/LaunchAgents'
    folder.mkdir(parents=True,exist_ok=True)
    domain='system' if args.system else f'gui/{os.getuid()}'
    spec={'Label':label,'ProgramArguments':command,'RunAtLoad':True,'KeepAlive':True,'ThrottleInterval':10,
          'WorkingDirectory':str(config.parent),'StandardOutPath':str(settings.state_dir/'service.log'),
          'StandardErrorPath':str(settings.state_dir/'service-error.log'),'Umask':0o077}
    path=folder/(label+'.plist')
    path.write_bytes(plistlib.dumps(spec))
    path.chmod(0o644)
    subprocess.run(['launchctl','bootout',domain+'/'+label],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    subprocess.run(['launchctl','bootstrap',domain,str(path)],check=True)
    print('Installed',label,'in',domain)
elif sys.platform.startswith('linux'):
    folder=Path('/etc/systemd/system') if args.system else Path.home()/'.config/systemd/user'
    folder.mkdir(parents=True,exist_ok=True)
    # systemd quoting is not shell expansion; reject control characters in paths.
    def quote(value):
        if any(c in value for c in '\n\r\x00'):raise ValueError('Invalid service path')
        return '"'+value.replace('\\','\\\\').replace('"','\\"').replace('%','%%')+'"'
    unit='''[Unit]
Description=Kaka Studio GPU Agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={command}
WorkingDirectory={directory}
Restart=always
RestartSec=10
UMask=0077

[Install]
WantedBy={target}
'''.format(command=' '.join(quote(v) for v in command),directory=quote(str(config.parent)),target='multi-user.target' if args.system else 'default.target')
    (folder/'kaka-gpu-agent.service').write_text(unit)
    control=['systemctl']+([] if args.system else ['--user'])
    subprocess.run(control+['daemon-reload'],check=True)
    subprocess.run(control+['enable','--now','kaka-gpu-agent.service'],check=True)
    print('Installed kaka-gpu-agent.service; user services require a login or administrator-configured lingering.')
elif sys.platform=='win32':
    service=[sys.executable,'-m','app.agents.windows_service']
    subprocess.run(service+['--config',str(config),'--startup','auto','install'],check=True)
    subprocess.run(['sc.exe','failure','KakaStudioGpuAgent','reset=','86400','actions=','restart/10000/restart/30000/restart/60000'],check=True)
    subprocess.run(service+['start'],check=True)
    print('Installed KakaStudioGpuAgent Windows service')
else:
    raise SystemExit('Unsupported service manager; run kaka-agent manually')
