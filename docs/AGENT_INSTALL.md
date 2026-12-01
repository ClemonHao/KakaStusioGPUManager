# Kaka Studio GPU Agent：安装与运维

4175 是中心；每台 GPU 电脑（包括中心本机）运行一个独立 Agent。安装包不含管理员账号、中心私钥或其他节点身份。要求 Python 3.12+，NVIDIA 驱动及节点本机可用的 ComfyUI；没有 NVIDIA GPU 的电脑仍可在线登记。

## 接入一台电脑

1. 管理员打开 `http://中心内网IP:4175/#nodes`，下载 Agent 安装包，解压到该电脑的固定目录。此包的 `agent.yaml` 已固定中心公钥指纹。
2. 安装 Python 3.12+。默认允许可信内网 ws，开启 mDNS。组播不通时，在 `agent.yaml` 设置 `server_url: ws://中心内网IP:4175/api/gpu/agents/ws`。不要使用中心的 127.0.0.1 地址配置远程电脑。
3. macOS/Linux 执行 `sh scripts/install-agent.sh`；Windows 在管理员 PowerShell 执行 `powershell -ExecutionPolicy Bypass -File scripts/install-agent.ps1`。安装过程从锁定依赖列表安装 Python 包，首次需要联网。离线环境应提前准备对应平台 wheel 仓库。
4. 在安装目录执行 `.venv/bin/kaka-agent inspect --config agent.yaml`（Windows 使用 `.venv\Scripts\kaka-agent.exe`），核对输出的节点 UUID、指纹和 GPU UUID。在 4175 批准对应节点。
5. 在 GPU 资源页面选择该节点，配置共享/专用方式、节点本机可达的 ComfyUI 地址和空闲阈值；等节点显示“已生效”后，才会进入任务候选。

中心不扫描未安装 Agent 的电脑；已运行 Agent 自动发现中心并登记。网络需允许中心 TCP 4175，自动发现需允许同链路 UDP 5353 组播。Agent 不开放 TCP 控制端口。非可信网络应在受控反向代理配置 wss，修改中心地址后保持原中心公钥指纹。

## 常驻运行

### Windows GPU 检测

GPU 枚举和单卡指标采集共用跨平台调用入口。Windows 按以下顺序查找：`KAKA_NVIDIA_SMI` 指定的绝对路径、PATH 中的 `nvidia-smi.exe`、`%SystemRoot%\System32\nvidia-smi.exe`、ProgramW6432 / ProgramFiles 下的 `NVIDIA Corporation\NVSMI\nvidia-smi.exe`。路径包含空格时无需额外给路径值添加引号，程序通过参数数组调用，不使用 Shell；后台采集不弹命令窗口。

常规安装无需手动配置路径。在安装包目录中用 PowerShell 检查：

```powershell
.\.venv\Scripts\kaka-agent.exe inspect --config .\agent.yaml
```

自定义驱动目录可在前台排错时指定：

```powershell
$env:KAKA_NVIDIA_SMI = 'D:\GPU Tools\nvidia-smi.exe'
.\.venv\Scripts\kaka-agent.exe inspect --config .\agent.yaml
```

这个 PowerShell 环境变量只作用于当前会话，安装器不会将它自动保存到 Windows 服务。常驻服务应使用默认驱动位置，或由管理员为服务进程配置相同环境。修改程序后保留原 `agent.yaml` 和 state_dir，停止并更新服务，再重新启动；不要覆盖节点身份。

配置、工作流 JSON 使用 UTF-8，兼容 UTF-8 BOM。Windows WDDM 驱动返回的 N/A 指标保持缺失；共享 GPU 不会因为缺少利用率等必要指标而被误判为空闲。未安装驱动、调用超时、路径错误依然返回不可用状态，不伪造空闲。

macOS 默认安装当前用户 LaunchAgent `com.kaka-studio.agent`，登录后自启、退出后保活；需要无用户登录也运行时，用管理员权限运行安装器 `--system` 安装 LaunchDaemon。Linux 默认 systemd 用户服务，登录后运行；用管理员权限安装 `--system` 可成为开机系统服务。用户服务不保证注销后运行，除非管理员配置 linger。Windows 安装自动启动 SCM 服务 `KakaStudioGpuAgent`，失败自动重启。

前台排错：`.venv/bin/kaka-agent run --config agent.yaml`。不要与服务使用同一 state_dir 同时运行，实例锁会拒绝第二进程。日志位于 state_dir 的 `agent.log`，自动滚动；OS 服务也有 stdout/stderr 日志。

macOS 管理：`launchctl kickstart -k gui/$(id -u)/com.kaka-studio.agent`。Linux 管理：`systemctl --user restart kaka-gpu-agent`；系统模式去掉 `--user`。Windows 管理：`sc.exe query KakaStudioGpuAgent` / `sc.exe stop KakaStudioGpuAgent`。

## 工作流和真实视频

每张 GPU 绑定一个已经启动的 ComfyUI 实例。节点管理员通过 `CUDA_VISIBLE_DEVICES` 或 Docker 的 GPU UUID 限定实例设备；同机多实例使用不同端口。Agent 不下载模型，不执行远程命令，不自动启动 ComfyUI。

在节点 `agent.yaml` 的 workflows 中登记导出的 **API 格式**工作流，并列出允许前端修改的字段。节点路径只对本机有效：

```yaml
workflows:
  h3-video:
    file: ./workflows/h3-api.json
    output_root: /opt/ComfyUI/output
    release_models_after: true
    bindings:
      prompt: {node: '6', input: text, type: string, max_length: 4000}
      seed: {node: '3', input: seed, type: integer, minimum: 0, maximum: 4294967295}
```

节点编号只是示例，必须按实际 H3 工作流修改。修改后重启 Agent，使中心获得新的工作流摘要。模型、插件和输入素材预先放到节点。当前没有素材自动分发接口。前端“节点任务”选择工作流、参数和可选目标节点；中心优先选专用空闲卡，再选满足持续空闲条件的共享卡。节点接单前再次检测；共享卡外部正常任务若不使用同一资源锁，只能尽力错峰，不能严格防止采样后争抢。

ComfyUI 通过 /prompt 提交并记录 prompt_id，通过 /history 查询完成，通过 /queue 核对取消对象。提交响应不明确时保留 uncertain，不盲目重复生成。仅收集 output_root 内支持类型的结果；结果上传中心后校验大小、SHA-256，并使用唯一存储键。前端每 5 秒刷新任务和结果，下载需要管理员会话。没有编造实时百分比；显示实际收到的阶段。

## 可靠性和数据

业务心跳默认 15 秒；Socket Ping/Pong 为 30/30 秒；60 秒无心跳停止派发，180 秒标记离线；GPU 采样 5 秒，状态上报最多 15 秒。断线指数退避到 30 秒并加随机抖动。断线或暂停接单不会释放已有任务的 GPU。

中心默认保存于执行引擎 `.runtime/hub/`：`hub.key` 中心身份、`hub.sqlite` 节点/设备/配置版本/任务/命令/事件去重/结果元数据、`files/` 结果。可以通过 `KAKA_AGENT_DB_URL` 使用独立 PostgreSQL 数据库。4175 使用单进程部署，暂不支持多副本连接路由。旧执行引擎的 Celery 队列及数据表独立，不会自动导入节点任务。

每台节点的 state_dir 保存 node.key、journal.sqlite、已应用配置、日志和本地结果；复制安装包时不要复制其他节点的 state_dir。备份/迁移时停止对应进程，并备份数据库、身份密钥、配置和文件；中心必须保留原身份才能被已配对节点信任。保持机器时间同步。GPU 热插拔和替换需维护窗口重新登记，不支持自动删改既有设备身份。

Mock 默认关闭。测试可显式设置 mock_enabled 并登记 source: mock，才会出现 mock-v1；该工作流只产出 JSON，不表示真实视频生成成功。

## 验证

`python -m pytest tests`：引擎、签名、持久状态、幂等、资源锁等回归。
`python scripts/smoke-agents.py`：临时中心与两个真实 WebSocket Mock Agent，覆盖审批、派发、上传校验、中心重启恢复和运行中取消；不写正式节点库。

实际 NVIDIA / H3 推理与 Windows/Linux 系统服务需要在对应设备部署后验收。

不安装常驻服务时，可直接运行根目录 `start_agent.py`，自动检查环境并准备依赖。控制中心使用 `start_console.py`。详见 [一键启动说明](ONE_CLICK_START.md)。
