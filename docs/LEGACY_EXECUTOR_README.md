# 独立 AI 执行引擎

可移植的 Docker 异步执行框架，包含任务 API、PostgreSQL、RabbitMQ、Celery Worker、事务发件箱、结果归档和签名 Webhook。接入方按服务凭证隔离，操作者 ID 由可信业务后端传入，不替代业务用户认证。

旧 Docker/Celery API 当前能完整执行 **mock 工作流**，输出带校验值的 JSON 文件；支持共享 GPU 的后台空闲检测、ComfyUI 绑定和专用 GPU 队列状态查询，见 [GPU 监控说明](docs/GPU_MONITORING.md)。真实 ComfyUI/H3 执行的适配边界已预留，尚未接入视频生成、素材上传、GPU 槽位调度或 S3。将 `backend` 设置为 `comfyui` 会拒绝创建任务并返回未就绪，不会假装生成成功。

## GPU 使用方式

两台电脑共四张 GPU 的示例采用“一张共享卡、三张 ComfyUI 专用卡”。共享卡照常处理正常任务；正常任务结束且持续空闲后，可成为 ComfyUI 的执行候选。监控 Agent 只负责读状态，不意味着它监控的 GPU 只能用于监控。

| 模式 | 正常用途 | ComfyUI 候选条件 |
| --- | --- | --- |
| `shared` | 处理正常任务，空闲时复用 | 硬件指标满足阈值、绑定实例队列为空，并达到持续空闲时长 |
| `comfyui` | 专供绑定的 ComfyUI 实例使用 | 实例队列为空；如额外配置硬件探测，也须确认硬件在线 |

共享卡默认每 5 秒检测，要求 GPU 利用率不超过 5%、显存用量不超过 1024 MiB、剩余显存不少于 8192 MiB，并连续满足条件 60 秒。阈值由外部配置调整，应根据正常任务和目标工作流实测设置。状态不明确时不进入候选。

`dispatch_eligible: true` 仅表示检测通过，尚未占用 GPU。新执行 Agent 已实现资源预留、节点复查和登记的 ComfyUI 工作流执行；旧监控接口不负责派发。正常任务若不受统一资源锁管理，不能保证它不会在检测后重新启动。

配置与部署见 [GPU 监控说明](docs/GPU_MONITORING.md)、[四张 GPU 配置示例](config/gpus.example.yaml)和 [Agent 配置示例](config/gpu-agent.example.yaml)。旧 `monitor_only` 模式不再支持，请改为 `shared`。

多机执行、4175 WebSocket 连接、内网自动发现和常驻 Agent，见 [多机 Agent 系统设计](docs/DISTRIBUTED_AGENTS.md)。新的执行 Agent 已实现，见 [安装与运维](docs/AGENT_INSTALL.md)。它与旧只读 Agent 和 Celery mock 接口独立运行。

## Docker 启动

在本目录运行，需要 Docker Compose v2 和 Python 3：

```bash
python3 scripts/prepare.py
docker compose up --build -d
docker compose ps
```

准备脚本生成随机开发凭证及本机配置，重复运行不会覆盖原凭证。Compose 使用独立的 `config/mock.docker.yaml`；本机模式使用 `config/local.yaml`。凭证不进入镜像，宿主机 `.runtime/secrets` 目录权限为 0700。Compose 挂载的单个凭证文件为 0644，以支持 Linux 非 root 容器读取；不要将该目录发布或提交。

API 默认只监听 `127.0.0.1:8080`。交互文档为 http://127.0.0.1:8080/docs 。任务接口使用 Bearer 服务凭证，位于 `.runtime/secrets/api_token`。只开放 API，PostgreSQL 和 RabbitMQ 不映射宿主机端口。数据库、队列和文件分别保存在命名卷中。

配置和凭证目录可分别通过 `EXECUTOR_CONFIG_FILE`、`EXECUTOR_SECRETS_DIR` 指定外部绝对路径。macOS Docker Desktop 需要能访问这些宿主机目录；若项目位于未共享的 `/opt` 下，可将这两项放到已共享目录，无需移动代码或改镜像。更换部署目录后仍须保留与数据库和 RabbitMQ 中一致的凭证。

如需远程接入，通过受控反向代理配置 TLS，再调整 `EXECUTOR_BIND`；服务凭证只由业务后端使用，不交给浏览器。

安装本机依赖后验证真实 RabbitMQ/Celery 链路：

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip install --no-deps -e .
.venv/bin/python scripts/mock_smoke.py
```

该命令创建任务、验证重复提交、等待 Worker 执行、下载结果并核对 SHA-256。它不使用手动 tick。

查看和停止：

```bash
docker compose logs --tail=100 api dispatcher worker notifier
docker compose down
```

`down` 保留数据卷；`down -v` 会删除数据，不用于正常停止。

## 无 Docker 的本机 mock 模式

Python 3.12 及以上。先安装依赖并运行准备脚本，再执行：

```bash
.venv/bin/ai-executor init
.venv/bin/ai-executor api --host 127.0.0.1
```

另一个终端运行：

```bash
.venv/bin/python scripts/mock_smoke.py --inline
```

`--inline` 通过 `/v1/mock/tick` 推进数据库中的执行步骤，不需要 RabbitMQ。也可另开终端运行 `.venv/bin/ai-executor mock-worker` 后，使用不带 `--inline` 的冒烟测试。不要将 inline/mock-worker 与 Celery 混合用于同一个部署。

本机 SQLite 模式用于单实例开发测试；多 Worker 的正式队列使用 Compose 中的 PostgreSQL。

## API 和任务协议

所有 `/v1` 接口均要求 `Authorization: Bearer <token>`。

| 接口 | 功能 |
| --- | --- |
| `POST /v1/jobs` | 幂等创建任务并写入待派发记录，返回 202 |
| `GET /v1/jobs/{id}` | 状态、错误码、已就绪结果 |
| `POST /v1/jobs/{id}/cancel` | 取消未完成的 mock 任务 |
| `POST /v1/jobs/{id}/retry` | 显式重试失败任务，最多默认 3 次执行 |
| `GET /v1/jobs/{id}/events?after=0&limit=100` | 按序号补取事件 |
| `GET /v1/jobs/{id}/deliveries` | 查看回调投递状态 |
| `POST /v1/jobs/{id}/deliveries/replay` | 重放重试耗尽的回调 |
| `GET /v1/artifacts/{id}/content` | 鉴权下载结果 |
| `GET /v1/workflows` | 已支持的工作流及输入结构 |
| `GET /v1/gpus?node_id=computer-a&mode=shared` | 查询指定节点的共享卡状态及候选资格，需 gpu_monitor 权限 |
| `GET /v1/gpus/{gpu_id}` | 单独检查某张共享卡或专用卡，需 gpu_monitor 权限 |
| `POST /v1/mock/jobs` | mock 测试任务入口 |
| `POST /v1/mock/tick?steps=3` | 推进当前接入方的 mock 任务，最多 10 轮 |
| `GET /health/live` | 进程存活 |
| `GET /health/ready` | 数据库结构和执行后端可用性 |

`mock_api_enabled` 默认 false，示例配置显式开启。关闭后 mock 测试入口返回 404；普通 `/v1/jobs` 在 mock 后端仍执行 mock 工作流。`duration_seconds` 是模拟等待时间，不是视频生成参数。

请求示例：

```json
{
  "idempotency_key": "project-01-shot-03-v2-candidate-01",
  "actor_id": "hao",
  "workflow": {"id": "mock-v1", "version": "1"},
  "inputs": {
    "prompt": "卡卡走入水族馆",
    "original_name": "镜头03候选.json",
    "duration_seconds": 0,
    "scenario": "success"
  },
  "metadata": {"project_id": "project-01", "shot_id": "shot-03", "revision": 2}
}
```

`scenario` 支持 `success`、`fail_once`（第一次执行失败，调用 retry 后成功）、`fail_always`。相同接入方、相同幂等键和相同内容返回原任务；内容不同返回 409。未知参数和路径形式的文件名会被拒绝。不接收任意 Shell 命令或任务指定的回调 URL。

## 结果键与文件写入

```text
results/v1/{client_id}/{UTC年}/{月}/{日}/{hash前2位}/{完整SHA256}.json
```

SHA-256 输入为 UTF-8 编码、按键排序的规范 JSON：版本、接入方、任务 ID、执行尝试 ID、NFC 规范化文件名、服务端 UTC 微秒时间、操作者 ID、媒体类型、输出槽位和 256 位安全随机数。

数据库 `artifacts` 保存原文件名、时间、操作者、随机数、键版本、存储键、内容 SHA-256、大小和状态。唯一约束为 `(storage_backend, storage_key)`；另以 `(job_id, attempt_id, output_slot)` 保证归档重试复用同一结果记录。

归档分为两个已提交阶段：先预占 `pending` 记录，再写文件。数据库键冲突时重新生成随机数，最多尝试 8 次。文件先写同目录临时文件并 fsync，再通过硬链接原子发布，目标存在时禁止覆盖；同键同内容视为成功恢复，同键不同内容标为 `artifact_conflict`。写入成功后更新 `ready`。存储根目录必须由服务独占管理，文件系统需支持原子硬链接和 fsync；对象存储将来通过条件写入适配。

结果键和内容校验值分开保存。mock 执行器只输出 JSON；底层存储键已预留 JSON、MP4、PNG、JPEG 和 WAV 类型映射，由可信执行器确认媒体类型后选择扩展名，不从原文件名任意推导。这不代表当前已接入视频生成。

## 队列与恢复

任务状态为 `queued → running → collecting → succeeded`，也可进入 `failed` 或 `cancelled`。失败任务通过显式 retry 创建新的执行尝试，保留历史。

API 在同一事务内保存任务、首次执行记录和 outbox。派发器使用发布确认发送持久化消息；发布后数据库提交失败会产生重复投递，Worker 通过步骤版本和数据库租约排除重复执行。每次只执行短步骤，模拟运行等待期间不占着 Celery 消费确认。

Worker 死亡后通过过期租约重新调度；已确认发布但长期未处理的任务也会被重新调度。mock 执行引用由任务和尝试确定，可安全恢复。归档 IO 临时失败保持 `collecting` 并重试，复用预占键。真实 ComfyUI 接入时必须实现提交结果不明确时的核对流程，不能直接沿用 mock 的确定性重提假设。

队列中的消息只含任务 ID 和步骤版本；数据库是状态依据。`/health/ready` 允许 RabbitMQ 暂时离线时接收任务，因为 outbox 可补发；它不代表所有 Worker 都健康。后台步骤失败保留待办并重试，日志避免输出含凭证的异常全文。

## Webhook

在接入方配置中加入固定的 `webhook_url`、`webhook_secret_file`，同时给 API 和 notifier 挂载该签名密钥。服务启动时校验配对配置。任务请求不能覆盖目标。

事件与任务状态同事务保存；通知单独领取租约并发送，失败指数退避，最多默认 8 次。发送中断可能重复投递，因此接收方按 `event_id` 去重、按 `sequence` 识别旧状态。不同事件不保证到达顺序。成功回调含结果索引和受鉴权下载路径，不暴露存储凭证。

签名：

```text
X-Webhook-Timestamp: Unix秒
X-Webhook-Signature: sha256=<HMAC-SHA256(secret, timestamp + "." + 原始请求体)>
X-Event-ID: 事件ID
```

接收方校验时间窗口及签名后持久化事件，再返回 2xx。密钥由外部 secret 文件读取。通知 URL、响应正文和异常详情不进入数据库；仅保存受控错误码。默认 private 网络封闭，API 另接入口网络以发布本机端口，notifier 另有出站网络；公司环境可按需进一步限制出站地址。

## 迁移与运行边界

迁移前先停止 API 接收新任务，再停止派发和 Worker，确认短步骤结束，备份 PostgreSQL 与 artifacts 卷，并保存外部配置、secrets 和镜像版本。迁移后恢复数据，再启动同版本服务。不要复制正在写入的数据库目录；PostgreSQL 使用 `pg_dump` / `pg_restore` 或一致性快照。RabbitMQ 数据可备份，但数据库可重新派发未完成任务；不修改未完成任务的工作流语义。

数据库初始化命令只用于 v1 首次建表或幂等检查。后续版本必须添加显式数据库迁移，不能以 `create_all` 替代升级。当前为单机可恢复部署，没有宣称主机故障自动高可用。命名卷、外部配置与 secrets 均需纳入备份。

任务、事件、outbox 和结果不会自动清理；上线前应按业务保留期限增加受控清理与磁盘配额。自动垃圾回收、素材上传、视频流式归档、S3、真实 GPU 取消和 GPU 槽位属于下一阶段，当前 mock 不伪造这些能力。

## 测试

```bash
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/python -m pytest -q
```

测试覆盖同名同时间唯一键、数据库键冲突重试、禁止覆盖、文件落盘后中断恢复、幂等提交、跨接入方隔离、重复消息、执行重试上限、取消、租约恢复、丢失消息补发和签名回调重试。`scripts/mock_smoke.py` 用于运行中部署的端到端验证。

GPU 测试另覆盖正常任务占用时禁止进入候选、连续空闲窗口、重复样本、间断采样、显存不足、ComfyUI 队列忙碌、远程 Agent 身份与样本校验。硬件探测使用 mock，仍需在真实 NVIDIA 主机验证驱动和指标采集。
