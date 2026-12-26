# 从创建提议到首份受管规则

## 创建边界
仅在 Bot 对话且维护者明确要求时，先查现有 Bot 是否已覆盖职责。对齐目的、归属机与工作区接管后果，明确批准提议内容后才发卡。
清除 ORCA_ENVIRONMENT、ORCA_PAIRING_CODE、ORCA_REMOTE_PAIRING，在原对话运行时显式路由。
本机提议用 `orca bot create --offer --name <名称> --purpose <一句职责> --environment local --json`。
异机提议用 `--on <已保存服务器>` 指定归属，先确认支持，不夹带工作树。普通终端无提议界面时停在清单。
只发创建卡。用户接受前没有新 Bot，拒绝或未决不落文件。创建批准不含后续治理授权。
接受后 `orca bot list --environment <目标环境ID> --json`，过滤转列，只认目标运行时本地注册行，不回显原始正文。
与维护者核定新稳定 ID、归属、bot.json 和已有初始 SOUL.md。重名、目标未纳入配置或命中自身都先停。

## 先备齐依赖
以下接 `gov.py`。`soul validate` 核模板 registry 与输出。公开 base 为两区，optionalSkills 仅提示，examples 不作模板或私包源。
确认实际引用与已登记来源。缺来源先转配置，不能由模板猜下载位置。没有私包需求则记录无依赖。
有依赖时先 `skills sync --host <环境ID> --bot <新ID> --skill <包名> --dry-run`，单列冲突、执行位与回退限制。
独立批准完整 plan_sha256 后 `skills sync --apply --plan-file <p>`，核 completed、全局未改及 `skills check --host <环境ID> --bot <新ID>`。
依赖缺失、试装失败或 R04 引用不通即停，不先写悬空引用。

## 首份受管 SOUL
`soul adopt --host <环境ID> --bot <新ID> --template base --dry-run`，对照初始职责与整份替换后果，确认个性化内容处理方案。
已经受管则转规则治理，不强制覆盖。另批本次计划后 `soul adopt --apply --plan-file <p>`。
核 verified、交易 ID 和 `soul check --host <环境ID> --bot <新ID> --template base`，交账已创建、已装、已接管及缺口。
失败保留已完成项与首备，不删 Bot 或自动卸包。
