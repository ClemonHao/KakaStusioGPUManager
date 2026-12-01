# Kaka Studio GPU Manager

独立仓库：git@github.com:ClemonHao/KakaStusioGPUManager.git

作为 KakaStudio 的 backend/gpu-manager Git submodule 使用，可独立提交和发布版本。目录职责：

- app/：GPU 检测、跨平台 Agent、LAN 发现、持久任务调度、ComfyUI 适配和独立 Docker 队列。
- gpu_console/：4175 配置与 Agent/任务 API，认证和审计由宿主通过回调提供；不导入卡卡业务数据库。
- web/：GPU 资源、计算节点、节点任务管理页面及界面资源。
- tests/：独立引擎、协议、资源锁和启动器测试。

配置、数据库、节点密钥不进入此仓库。Kaka 宿主默认使用 backend/config 和 backend/.runtime，控制台加载本模块 web。GPU 的 standalone Agent 安装包带 app 与启动器，不需要部署整个卡卡前端。

宿主集成入口是 gpu_console.config_api.install_routes 与 gpu_console.agents_api.install_routes（注入 current 和 audit_event），GPUConsole 的 audit_event/runtime_root 用于隔离宿主审计与运行目录。业务项目、账号和审计实现留在主仓库。

start_agent.py 可单独运行；start_console.py 是宿主集成启动器，默认寻找父目录中的卡卡后端，也可用 --portal-root 指定后端根目录。Python 3.12+；KAKA_VENV_ROOT 可指定共享虚拟环境。模块单独运行 Agent 时用根 agent.yaml；宿主兼容入口会读取宿主 config/agent.local.yaml。

不要直接对主仓库执行全量覆盖更新。先在本仓库提交并推送，再由主仓库更新 gitlink，锁定已审核的具体提交。发布时先推送本仓库提交，再推送引用它的主仓库提交。

[Agent 安装](docs/AGENT_INSTALL.md) · [一键启动](docs/ONE_CLICK_START.md) · [分布式设计](docs/DISTRIBUTED_AGENTS.md) · [原执行引擎说明](docs/LEGACY_EXECUTOR_README.md)
