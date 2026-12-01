# Agent 与 Console 一键启动

两个启动入口都位于执行引擎根目录，同一份文件兼容 Windows / Linux / macOS：

- `start_agent.py`：只启动本机 Agent。
- `start_console.py`：只启动 GPU Console，默认 4175。

它们是项目入口，不是独立打包的 exe；必须与 app/、requirements.lock 放在一起。需先安装 Python 3.12+。Windows 安装 Python 时建议安装 Python Launcher；macOS/Linux 使用 python3。首次自动创建 .venv 并安装锁定依赖，需要联网或已配置离线 pip 源；后续直接复用环境，不会每次安装。两入口并发首次初始化使用同一个跨进程锁。

## Windows

在目录中打开 PowerShell：

```powershell
py -3.12 .\start_agent.py
py -3.12 .\start_console.py
```

分别在两个窗口运行。已将 .py 文件关联到 Python 3.12+ 时，也可通过系统关联运行；命令行适合查看错误。无需管理员权限，除非安装目录、端口或防火墙策略需要。

## Linux / macOS

```sh
python3 start_agent.py
python3 start_console.py
```

或给予执行权限后使用 `./start_agent.py` 和 `./start_console.py`。未发现 Python 3.12+ 会明确报错；Linux 无法创建虚拟环境时请安装对应的 python3-venv。

## 启动检查

共同检查系统、Python、虚拟环境、依赖和文件路径。配置和状态目录必须可写。缺失 Python 不会自动修改系统环境。

Agent 优先读取根目录 `agent.yaml`，其次 `config/agent.local.yaml`；可使用 `--config` 指定外部文件。自动枚举本机 NVIDIA GPU，检查显式中心地址的 TCP 可达性。未检测到 GPU 仍可作为 0 GPU 节点连接；中心暂不可达时持续重连。没有中心指纹的配置不会被自动生成，请从 Console 的计算节点页面下载安装包。已有 Agent 服务使用同一状态目录运行时，实例锁拒绝重复启动。

Console 自动寻找根目录 console/，或相邻 ai_frontend/aquarium-portal、aquarium-portal；也可指定 `--portal-root` 或 KAKA_PORTAL_ROOT。必须保留完整 backend/、dist/ 和种子 JSON 文件。启动前检测地址和端口，已有 Kaka GPU Console 时直接打开现有入口，其他进程占用时退出并提示，不杀进程。新建中心的默认 GPU 配置为空、Mock 关闭；仅在账号库完全为空时生成随机初始管理员，凭证保存在账号库旁的 console-bootstrap-admin.txt，已有账号不修改。Console 同一 Hub 数据目录只允许一个活动中心，即使更换端口也不能启动第二个。

Console 启动就绪后默认打开浏览器，使用 `--no-browser` 关闭。自定义监听地址使用 `--host`，默认 0.0.0.0 允许内网访问。自定义 `--port` 时禁用默认 4175 mDNS 公告，Agent 需手动填写实际地址。4173/4174 不由此入口启动或重启。

## 检查与高级参数

```sh
python3 start_agent.py --check --config /path/to/agent.yaml
python3 start_console.py --check --portal-root /path/to/aquarium-portal
python3 start_console.py --portal-root /path/to/aquarium-portal --host 127.0.0.1 --port 4175 --no-browser
```

Windows 将 python3 换为 py -3.12，路径按本机填写。`--check` 只检查，不安装依赖、不创建配置和账号，也不启动服务；首次还没有 .venv 时会提示先执行正常启动。`--no-install` 禁止自动创建虚拟环境和安装依赖，缺失即退出。外部配置路径由 `--config` 指定；Console 也读取 KAKA_GPU_CONFIG、KAKA_DB_PATH、KAKA_AGENT_DB_URL 等既有环境变量，不执行 .env 或 shell 文件。

一键启动在前台运行，Ctrl+C 停止；关闭窗口也会停止，不能替代 OS 常驻服务。需要开机自启和崩溃保活时，继续使用 [Agent 服务安装器](AGENT_INSTALL.md) 和对应 Console 服务管理器。不要在不同目录复制同一节点 state_dir，也不要覆盖已有身份密钥。

Windows GPU 采集支持 PATH、System32、NVSMI 目录和 KAKA_NVIDIA_SMI 绝对路径；配置读写采用 UTF-8。Console 配置锁使用 Windows 字节锁 / POSIX flock，结果写入保留文件 fsync，目录 fsync 仅用于 POSIX。Windows 数据目录请使用支持硬链接的本地 NTFS 卷，避免放在不支持这些语义的网络共享或 FAT 卷上。
