# 共享 GPU 空闲检测与 ComfyUI 绑定

GPU 分为两种用途：`shared` 可以先处理正常任务，检测到持续空闲时成为 ComfyUI 的候选执行资源；`comfyui` 为专用资源，主要按绑定实例的任务队列判断状态。原 `monitor_only` 含义不符合业务需求，已移除，旧配置须改为 `shared`。

本文说明旧监控接口。新执行 Agent 已接入 4175 节点管理和持久任务派发，详见 [Agent 安装](AGENT_INSTALL.md)。旧接口当前实现后台周期监测、单卡查询和候选资格判断。实际 GPU 预留、任务提交、正常任务与 ComfyUI 的互斥协调尚未接入；`dispatch_eligible` 是检测结果，`dispatch_enabled` 和 `scheduler_integrated` 仍为 false。不能把候选状态当成已经成功分配任务。

Kaka Studio 已增加本地 GPU 控制台 http://127.0.0.1:4175 ，可以查看设备状态、编辑共享或专用方式、ComfyUI 绑定与空闲阈值。控制台直接读写执行引擎的外部配置，并使用门户的独立管理员会话。保存后控制台监控重新载入；独立执行引擎仍需重启或重新载入配置。部署与权限见 [GPU 控制台说明](../../ai_frontend/aquarium-portal/docs/GPU_CONSOLE.md)。

## 业务流程与实现范围

共享 GPU 继续承担原有正常任务。ComfyUI 利用其空闲时段，监控并不把它变成一张不接任务的专用卡。

```mermaid
flowchart TD
    A[共享 GPU 处理正常任务] --> B[后台检测硬件与 ComfyUI 队列]
    B --> C{是否满足空闲条件}
    C -->|否| D[不进入候选并重置观察窗口]
    D --> B
    C -->|是| E[累计连续空闲时间]
    E --> F{达到配置时长}
    F -->|否| B
    F -->|是| G[标记为 ComfyUI 可分配候选]
    G -. 派发阶段待接入 .-> H[数据库原子预留 GPU]
    H --> I[节点复查并提交 ComfyUI]
    I --> J[跟踪完成并释放资源]
    J --> B
```

| 能力 | 当前状态 |
| --- | --- |
| 共享卡与专用卡配置、ComfyUI 地址绑定 | 已实现配置校验；未自动验证实际设备绑定 |
| 指定 GPU 的本机或远程硬件采样 | 已实现；真实设备需实机验证 |
| ComfyUI 队列状态查询、后台采样和持续空闲判断 | 已实现 |
| GPU 原子预留、节点接单复查、真实生成与完成后释放 | 待接入 |
| 正常任务与 ComfyUI 共用资源锁、优先级和抢占 | 待接入；当前不会终止正常任务 |

## 两台电脑四张 GPU

[中央配置示例](../config/gpus.example.yaml) 中，电脑 A 第一张卡为 shared，其余三张卡分别绑定专用 ComfyUI。每张卡使用自己的 GPU UUID 和独立 ComfyUI 实例。示例地址与 UUID 都需替换为实际值。

```yaml
gpu_monitor_poll_seconds: 5
clients:
  - id: kaka-studio
    token_file: .runtime/secrets/api_token
    gpu_monitor: true

gpus:
  - id: a-shared
    node_id: computer-a
    gpu_uuid: GPU-REPLACE-A1
    mode: shared
    comfyui_url: http://192.168.1.101:8189
    monitor:
      source: remote
      agent_url: http://192.168.1.101:8090
      token_file: .runtime/secrets/gpu_agent_token
    shared_policy:
      max_utilization_percent: 5
      max_memory_used_mib: 1024
      min_memory_free_mib: 8192
      idle_seconds: 60
  - id: a-comfy
    node_id: computer-a
    gpu_uuid: GPU-REPLACE-A2
    mode: comfyui
    comfyui_url: http://192.168.1.101:8188
```

共享卡允许绑定 ComfyUI；暂时未配置地址时仍能读取硬件指标，但状态为 `unbound`，不会成为候选。专用卡必须有绑定地址。每张卡 UUID、配置 ID 和 ComfyUI 地址均不可重复。ComfyUI 容器实际设备绑定必须与配置一致，配置本身不能证明远端实际用了哪张卡，故返回 `binding.verified: false`。同机多卡推理要另行实现资源组。

## 共享卡如何判定空闲

需同时满足硬件在线、采样有效、GPU 利用率不超过上限、显存用量不超过上限、剩余显存达到要求，以及 ComfyUI 的运行和待执行队列都为空。

以上条件持续达到 `idle_seconds` 后才返回 `dispatch_eligible: true`。默认每 5 秒后台采样，空闲观察窗口 60 秒；正常任务活跃、显存仍被占用、队列非空、设备禁用、查询异常或采样间隔过大时重置观察窗口。相同时间戳的重复样本不能累计空闲时长。服务重启会重新观察，不继承旧的空闲结论。

| 配置项 | 默认值 | 作用 |
| --- | --- | --- |
| `gpu_monitor_poll_seconds` | 5 秒 | 中央 API 后台监测周期 |
| `shared_policy.max_utilization_percent` | 5 | 当前 GPU 利用率上限，单位 % |
| `shared_policy.max_memory_used_mib` | 1024 | 当前显存用量上限，单位 MiB |
| `shared_policy.min_memory_free_mib` | 8192 | 当前剩余显存下限，单位 MiB |
| `shared_policy.idle_seconds` | 60 秒 | 连续空闲观察时长 |
| `gpu_sample_max_age_seconds` | 30 秒 | 硬件样本最大允许年龄 |
| `gpu_probe_timeout_seconds` | 3 秒 | 单次网络请求或采集命令超时 |

例如共享卡在 80% 利用率、12000 MiB 显存用量时不进入候选；正常任务结束后降至阈值内，仍须连续观察满 60 秒。中途再次忙碌则重新计时。采样间隔超过监测周期三倍或样本最大年龄两者中的较小值，也会重新开始观察。

| 状态 | 含义 |
| --- | --- |
| `busy` | 正常任务占用、显存条件不符，或 ComfyUI 有任务 |
| `waiting_idle` | 当前条件符合，但持续空闲时间还不够 |
| `idle` | 当前检测允许作为 ComfyUI 候选 |
| `unknown` | 采样无效、指标缺失，或状态无法确认 |
| `offline` | ComfyUI 无法连接 |
| `unbound` | 尚未配置共享卡的 ComfyUI 地址 |
| `disabled` | 配置中暂停使用 |

显存阈值是示例，不是 H3 的硬件需求结论，应按工作流实测设置。正常任务处于等待阶段但仍占用显存时，不应仅按低利用率判断空闲。共享卡上的 ComfyUI 也应在任务完成后按实际需要卸载模型释放显存，否则常驻模型可能使硬件空闲条件一直不成立；当前代码不自动卸载或终止其他进程。

专用卡按 `/queue` 的 `queue_running` 和 `queue_pending` 判断：都为空为 idle，否则 busy；离线、无效响应不判为空闲。若为专用卡额外配置硬件探测，硬件异常也会阻止候选资格。

后台检测和接口检测共用同一份进程内观察窗口。多 API 进程各自重新观察；正式调度接入时需以中央数据库分配记录为准。查询不会保存历史曲线，不需要数据库迁移。

## 检测与派发的边界

实际接入任务派发时，应执行“检测空闲 → 在数据库原子预留 GPU → 节点立即复查 → 提交 ComfyUI → 跟踪 prompt_id → 完成核对后释放”。硬件低利用率和显存条件只能提供空闲信号，不能阻止其他正常任务在检测后启动。

如果要求正常任务与 ComfyUI 绝不同时占用，正常任务也须通过节点统一资源锁或统一调度入口。无法控制正常任务的启动时，只能提供尽力而为的错峰使用，不能宣称已经保证互斥。后续派发器应在发现正常任务再次占用时停止追加任务；当前仅更新检测状态，不实现抢占或自动杀进程。

## 单卡查询

中央服务使用 Bearer 凭证，接入方需显式设置 `gpu_monitor: true`。此权限能查看整个执行引擎 GPU 清单，仅交给受信业务后端。

```text
GET /v1/gpus
GET /v1/gpus?node_id=computer-a
GET /v1/gpus?mode=shared
GET /v1/gpus/a-shared
```

响应包含硬件指标、队列数量、候选资格、未满足条件的原因及已连续观察的空闲时长。无法获取的指标保留 null，不伪造为 0。单卡查询也会进行实时复查；列表最多并行探测 8 个设备。

检测通过时的响应节选示例（不是实际硬件测量记录）：

```json
{
  "id": "a-shared",
  "node_id": "computer-a",
  "gpu_uuid": "GPU-REPLACE-A1",
  "mode": "shared",
  "status": "idle",
  "dispatch_eligible": true,
  "eligibility_reason": "shared_gpu_idle",
  "idle_for_seconds": 60.0,
  "dispatch_enabled": false,
  "scheduler_integrated": false
}
```

常见 `eligibility_reason`：

| 原因 | 含义 |
| --- | --- |
| `normal_workload_busy` | 利用率高于上限 |
| `normal_workload_memory_in_use` | 显存用量高于上限 |
| `insufficient_free_memory` | 剩余显存不足 |
| `comfyui_not_idle` | 实例队列非空，或实例当前无法确认空闲 |
| `idle_window_not_reached` | 尚未达到连续空闲时长 |
| `awaiting_new_sample` | 重复或倒序样本，等待新采样 |
| `hardware_metrics_missing` / `stale_gpu_sample` | 指标缺失或样本过期 |
| `comfyui_not_bound` | 共享卡尚未绑定实例 |
| `shared_gpu_idle` | 共享卡满足检测条件，可作为候选 |

## GPU 所在电脑的只读 Agent

Agent 负责只读采样，不运行推理任务，也不把 GPU 设置为独占监控用途。它不需要数据库、RabbitMQ、模型或 Docker Socket。通过指定 UUID 调用 `nvidia-smi`，查询利用率、显存、温度等指标。原生监控用 `source: nvidia_smi`，另一台电脑由中央服务通过 `source: remote` 查询。

运行 `python3 scripts/prepare.py` 会生成独立 `.runtime/secrets/gpu_agent_token`，不会覆盖已有凭证。中央服务和对应 Agent 使用同一节点密钥，不与业务 API 凭证混用。

复制并编辑 [Agent 示例](../config/gpu-agent.example.yaml)，将两个 secret 路径改成原生机器的实际密钥路径：

```bash
EXECUTOR_CONFIG=/绝对路径/agent.yaml .venv/bin/ai-executor gpu-agent --host 127.0.0.1 --port 8090
```

远程查询时使用 GPU 主机的内网/VPN 监听地址，限制只允许中央服务访问。Agent 提供：

```text
GET /health/live
GET /internal/gpus/{GPU-UUID}   # 节点 Bearer 凭证
```

只接受配置且启用的本机 UUID；未知设备返回 404。缺驱动、超时和格式异常返回 unknown。中央服务检查 UUID、指标范围、mock 标记和采样时间，默认最大样本年龄 30 秒，两台机器需同步时间。

Linux NVIDIA 主机安装驱动和 NVIDIA Container Toolkit 后，可用独立 Compose：

```bash
MONITOR_GPU_UUID=GPU-实际UUID \
GPU_AGENT_CONFIG_FILE=/绝对路径/agent.yaml \
GPU_AGENT_TOKEN_FILE=/绝对路径/gpu_agent_token \
GPU_AGENT_BIND=127.0.0.1 \
docker compose -f compose.gpu-agent.yaml up --build -d
```

Docker 配置采用示例中的 `/run/secrets/gpu_agent_token` 路径，UUID 与 `MONITOR_GPU_UUID` 一致。Agent 只获得指定 GPU 的 utility 能力，没有 compute 能力；设备可见性不等于独占，正常任务和对应 ComfyUI 仍可使用这张卡。Agent 容器非 root、根文件系统只读。中央服务在 Docker 中运行时也需挂载配置引用的节点密钥。

## Mock 测试

启用 `mock_api_enabled: true`，可模拟正常任务占用与释放：

```yaml
monitor:
  source: mock
  mock_status: online
  mock_utilization_percent: 80
  mock_memory_total_mib: 24576
  mock_memory_used_mib: 12000
```

将利用率及显存用量改低后，仍需满足观察窗口和 ComfyUI 空队列条件。Mock 会明确标记 `hardware.mock: true`；关闭 mock 后此配置校验失败。自动测试覆盖共享卡可绑定、正常任务占用阻止候选、持续空闲、间断采样、过期样本和 ComfyUI 忙碌场景，不能替代 NVIDIA 主机实测。

接口参考：[nvidia-smi](https://docs.nvidia.com/deploy/nvidia-smi/index.html)、[ComfyUI 队列](https://docs.comfy.org/development/comfyui-server/comms_routes)。
