"""Stdlib-only bootstrap until the project virtual environment is ready."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

ROOT=Path(__file__).resolve().parents[1]
MODULES=('fastapi','uvicorn','sqlalchemy','psycopg','celery','httpx','yaml','websockets','zeroconf','cryptography')


def execute(command):
    result=subprocess.run([str(value) for value in command],check=False)
    if result.returncode:raise RuntimeError('子进程失败，退出码 '+str(result.returncode))


def usable_python(command):
    try:
        result=subprocess.run([*command,'-c','import sys; print(int(sys.version_info >= (3,12)))'],
                              capture_output=True,text=True,timeout=10)
        return result.returncode==0 and result.stdout.strip()=='1'
    except (OSError,subprocess.TimeoutExpired):return False


def runtime(entry,args):
    venv=Path(os.getenv('KAKA_VENV_ROOT',str(ROOT/'.venv'))).resolve()
    executable=venv/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
    if not executable.is_file():
        if args.check or args.no_install:raise RuntimeError('缺少 .venv，请去掉 --check / --no-install 完成首次初始化。')
        candidates=[[sys.executable]]
        if os.name=='nt' and shutil.which('py'):candidates.append(['py','-3.12'])
        for name in ('python3.14','python3.13','python3.12','python3','python'):
            found=shutil.which(name)
            if found:candidates.append([found])
        python=next((candidate for candidate in candidates if usable_python(candidate)),None)
        if not python:raise RuntimeError('未找到 Python 3.12+，请安装后重新启动。Linux 还需对应的 python3-venv。')
        print('[准备] 创建独立 .venv',flush=True)
        from .filelock import exclusive_lock
        with exclusive_lock(venv.parent/'.runtime/bootstrap.lock',timeout=120):
            if not executable.is_file():execute([*python,'-m','venv',venv])
    if not usable_python([str(executable)]):raise RuntimeError('.venv 损坏或 Python 低于 3.12；请修复虚拟环境，不要删除配置或 data。')
    if Path(sys.prefix).resolve()!=venv:
        return subprocess.call([str(executable),str(entry),*sys.argv[1:]])
    missing=[]
    for module in MODULES+ (('win32service',) if os.name=='nt' else ()):
        try:__import__(module)
        except ImportError:missing.append(module)
    if missing:
        if args.check or args.no_install:raise RuntimeError('依赖缺失：'+', '.join(missing)+'；去掉 --no-install / --check 自动安装。')
        print('[准备] 安装锁定依赖（首次需要网络或预配置的离线 pip 源）',flush=True)
        from .filelock import exclusive_lock
        with exclusive_lock(venv.parent/'.runtime/bootstrap.lock',timeout=120):
            execute([sys.executable,'-m','pip','install','-r',ROOT/'requirements.lock'])
    print('[通过] Python '+platform.python_version()+' / 依赖就绪',flush=True)
    return None


def writable(path):
    existing=Path(path)
    while not existing.exists() and existing!=existing.parent:existing=existing.parent
    if not os.access(existing,os.W_OK):raise RuntimeError('目录不可写：'+str(existing))


def console_url(host,port):
    host='127.0.0.1' if host=='0.0.0.0' else '::1' if host=='::' else host
    return f'http://[{host}]:{port}' if ':' in host else f'http://{host}:{port}'


def port_state(host,port):
    family=socket.AF_INET6 if ':' in host else socket.AF_INET
    try:
        with socket.socket(family,socket.SOCK_STREAM) as server:
            if os.name=='nt':server.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            server.bind((host,port))
        return 'free'
    except OSError as error:
        # Distinguish a Kaka console from other listeners; never kill either one.
        address='127.0.0.1' if host=='0.0.0.0' else '::1' if host=='::' else host
        if ':' in address:address='['+address+']'
        try:
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f'http://{address}:{port}/api/health',timeout=2) as reply:
                health=json.loads(reply.read(4096))
            with opener.open(f'http://{address}:{port}/',timeout=2) as reply:
                html=reply.read(131072).decode('utf-8',errors='replace')
            if health.get('status')=='ok' and 'gpu.js' in html:return 'running'
        except (OSError,ValueError,urllib.error.URLError):pass
        raise RuntimeError(f'端口 {port} 不可绑定或被其他程序占用；请检查监听地址/权限或改用 --port。') from error


def agent(args):
    from .agents.config import AgentConfig
    from .agents.client import detect_gpus
    path=Path(args.config).resolve() if args.config else next((p for p in (ROOT/'agent.yaml',ROOT/'config/agent.local.yaml') if p.is_file()),ROOT/'agent.yaml')
    if not path.is_file():raise RuntimeError('缺少 '+str(path)+'；请从 4175 计算节点页面下载安装包，保留其中已配对的 agent.yaml。')
    config=AgentConfig.load(path)
    from .agents.runner import workflow_capabilities
    workflow_capabilities(config)
    writable(config.state_dir)
    gpus=config.gpus or detect_gpus('startup-check')
    print('[通过] Agent 配置：'+str(path),flush=True)
    print('[检测] '+str(len(gpus))+' 张 GPU'+('（Mock 已开启）' if config.mock_enabled else ''),flush=True)
    if not gpus:print('[提示] 未检测到 NVIDIA GPU，将作为 0 GPU 节点连接；请核实驱动及 nvidia-smi。',flush=True)
    if config.server_url:
        from urllib.parse import urlsplit
        url=urlsplit(config.server_url)
        try:
            with socket.create_connection((url.hostname,url.port or (443 if url.scheme=='wss' else 80)),timeout=2):pass
            print('[通过] 中心 TCP 可达（身份认证由 Agent 连接后核对）',flush=True)
        except OSError:print('[提示] 中心暂不可达，启动后会自动重连。',flush=True)
    else:print('[检测] 将通过 mDNS 查找已配对的中心。',flush=True)
    if args.check:return 0
    print('[启动] Agent；Ctrl+C 停止。操作系统服务已在运行时会拒绝重复实例。',flush=True)
    from .agents.cli import main as run_agent
    sys.argv=['kaka-agent','run','--config',str(path)]
    run_agent()
    return 0


def resolve_portal(value):
    candidates=[Path(value)] if value else [ROOT/'console',ROOT.parent,ROOT.parent.parent/'ai_frontend/aquarium-portal']
    for path in candidates:
        if (path/'backend/main.py').is_file() and ((ROOT/'web/gpu.html').is_file() or (path/'dist/gpu.html').is_file()):return path.resolve()
    raise RuntimeError('未找到 Console 源码。请使用 --portal-root 指定 aquarium-portal 目录，或设置 KAKA_PORTAL_ROOT。')


def console_environment(portal,config):
    os.environ['KAKA_SURFACE']='gpu'
    os.environ['KAKA_GPU_MODULE_ROOT']=str(ROOT)
    os.environ['KAKA_GPU_STATE_DIR']=str(portal/'.runtime/hub')
    os.environ['KAKA_EXECUTOR_ROOT']=str(ROOT)
    os.environ['KAKA_GPU_CONFIG']=str(config)
    sys.path.insert(0,str(portal))


def initialize_console(config,portal):
    if not config.exists():
        config.parent.mkdir(parents=True,exist_ok=True)
        token=portal/'.runtime/secrets/api_token'
        token.parent.mkdir(parents=True,exist_ok=True)
        if not token.exists():
            with token.open('x',encoding='utf-8') as stream:stream.write(secrets.token_hex(32)+'\n')
            token.chmod(0o600)
        import yaml
        with config.open('x',encoding='utf-8') as stream:
            yaml.safe_dump({'clients':[{'id':'kaka-studio','token_file':str(token)}],'gpus':[],
                            'mock_api_enabled':False},stream,sort_keys=False)
        print('[初始化] 已创建空 GPU 配置，Mock 默认关闭。',flush=True)
    from backend.database import DB_PATH,initialize,db,now,password_hash,audit
    initialize()
    with db(write=True) as connection:
        if not connection.execute('SELECT 1 FROM users LIMIT 1').fetchone():
            import uuid
            password=secrets.token_urlsafe(24);uid=str(uuid.uuid4())
            credential=DB_PATH.parent/'console-bootstrap-admin.txt'
            with credential.open('x',encoding='utf-8') as stream:stream.write('用户名：admin\n密码：'+password+'\n')
            credential.chmod(0o600)
            connection.execute('INSERT INTO users(id,username,display_name,password_hash,status,role,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',
                (uid,'admin','Admin',password_hash(password),'active','admin',now(),now()))
            audit(connection,uid,'user.bootstrap_admin',uid)
            print('[初始化] 初始管理员凭证已写入 '+str(credential)+'；已有管理员不会被覆盖。',flush=True)


def console(args):
    portal=resolve_portal(args.portal_root)
    config=Path(args.config or os.getenv('KAKA_GPU_CONFIG',str(portal/'config/local.yaml'))).resolve()
    writable(portal/'.runtime');writable(config)
    console_environment(portal,config)
    from backend.database import DB_PATH
    writable(DB_PATH)
    if config.exists():
        from .config import Settings
        import yaml
        Settings.model_validate(yaml.safe_load(config.read_text(encoding='utf-8-sig')))
    print('[通过] Console 源码：'+str(portal),flush=True)
    state=port_state(args.host,args.port)
    base=console_url(args.host,args.port)
    url=base+'/#nodes'
    if state=='running':
        print('[就绪] Console 已运行：'+url,flush=True)
        if not args.check and not args.no_browser:webbrowser.open(url)
        return 0
    print('[通过] 监听端口 '+str(args.port)+' 可用',flush=True)
    if args.check:return 0
    from .filelock import exclusive_lock
    with exclusive_lock(portal/'.runtime/console.launch.lock',timeout=0):
        initialize_console(config,portal)
        print('[启动] Console：'+url+'；Ctrl+C 停止。',flush=True)
        if args.port!=4175:
            os.environ['KAKA_AGENT_DISCOVERY']='0'
            print('[提示] 自定义端口禁用默认 4175 mDNS 公告；Agent 请填写实际 server_url。',flush=True)
        if not args.no_browser:
            def open_ready():
                opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
                for _ in range(60):
                    try:
                        with opener.open(base+'/api/health',timeout=1) as reply:
                            if json.loads(reply.read(4096)).get('status')=='ok':webbrowser.open(url);return
                    except (OSError,ValueError):pass
                    time.sleep(.5)
            threading.Thread(target=open_ready,daemon=True).start()
        import uvicorn
        uvicorn.run('backend.main:app',host=args.host,port=args.port,workers=1,access_log=False,
                    ws_max_size=262144,ws_ping_interval=30,ws_ping_timeout=30)
    return 0


def main(kind):
    parser=argparse.ArgumentParser(description='Kaka '+kind+' 跨平台一键启动（Python 3.12+）')
    parser.add_argument('--config',help='外部 YAML 配置路径')
    parser.add_argument('--check',action='store_true',help='只检查，不安装依赖或启动服务')
    parser.add_argument('--no-install',action='store_true',help='依赖缺失时直接报错')
    if kind=='console':
        parser.add_argument('--portal-root',default=os.getenv('KAKA_PORTAL_ROOT'))
        parser.add_argument('--host',default='0.0.0.0')
        def port_number(value):
            try:port=int(value)
            except ValueError:raise argparse.ArgumentTypeError('端口必须为整数')
            if not 1<=port<=65535:raise argparse.ArgumentTypeError('端口必须在 1–65535 之间')
            return port
        parser.add_argument('--port',type=port_number,default=4175,metavar='PORT')
        parser.add_argument('--no-browser',action='store_true')
    args=parser.parse_args()
    try:
        if platform.system() not in ('Windows','Linux','Darwin'):raise RuntimeError('不支持的系统：'+platform.system())
        print('[系统] '+platform.system()+' / '+platform.machine(),flush=True)
        entry=ROOT/('start_'+kind+'.py')
        result=runtime(entry,args)
        if result is not None:return result
        return agent(args) if kind=='agent' else console(args)
    except KeyboardInterrupt:
        print('\n已停止。',flush=True);return 130
    except BlockingIOError:
        print('[提示] 已有相同实例运行，请使用现有服务。',file=sys.stderr);return 1
    except Exception as error:
        # Configuration errors may contain secret values; show only generic type for them.
        message=str(error) if isinstance(error,(RuntimeError,FileNotFoundError)) else type(error).__name__+'；请检查配置、目录权限和运行环境。'
        print('[失败] '+message,file=sys.stderr,flush=True);return 1
