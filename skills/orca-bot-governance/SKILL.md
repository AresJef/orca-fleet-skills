---
name: orca-bot-governance
description: "仅人工点名时手动校验、同步 Bot SOUL 与私有技能，支持孵化和事务救援。Bot SOUL and private skill checks, sync, incubation and recovery. Not for global skills or backups. 调用不授权写盘，无定时任务。全局技能归 orca-fleet-ops，备份归 orca-bot-backup。"
metadata:
  short-description: "手动校验和同步 Bot SOUL 与私有技能，支持孵化、回滚和清理。"
  version: "1.1.0"
---

# Orca Bot 规则与私包治理

从注册安装根定位脚本。尚未验活 Python 3.9+ 时先读[配置向导](references/setup-and-config.md) S1，跳过 Windows 的 WindowsApps 假桩和 macOS 缺少 CLT 时的 `/usr/bin/python3`。
固定已验活的解释器绝对路径。下文和附件的治理命令均接在 `"<python>" -I -B "<skill-dir>/scripts/gov.py"` 后。

显式 `rollback` 或 `cleanup-backups` 在加载配置前直达[私包与救援](references/private-skills.md)「救援优先」，无需等到 `ready`。
普通请求先运行 `setup scan --local-only`，按 JSON 的 `config_state` 分流。
- `ready` 表示配置有效，直接办理原请求。
- `absent` 时转配置向导 S2，先排除入口迁移，再决定是否首配。
- `blocked` 即使退出 0 也要停写，报告 `blocked_reason` 并核账。
- 若 `bot.json` 损坏等身份问题导致 `SELF_BOT_IDENTITY_CORRUPT`，脚本退出 1。立即停步，禁止降级为全局安装。

## 每阶段只读一份
按当前任务选附件，切换阶段时重新选择。若对应附件缺失、与主干规则冲突或对象和状态有任何不明，停在受影响的动作前，报告缺口，不凭记忆猜参数或授权。

| 任务与附件 | 入口 | 操作边界 |
| --- | --- | --- |
| [首配与改配](references/setup-and-config.md) | `setup scan`、`config apply` | 只写外置主配置，覆盖层只读 |
| [SOUL 治理](references/soul-governance.md) | `soul validate`、`soul check`、`soul sync`、`soul adopt`、`soul tag` | 自身 `SOUL.md` 只可检查，禁止写入和回滚 |
| [私包与自更新](references/private-skills.md) | `skills check`、`skills sync`、`skills uninstall` | 只动目标 Bot 私包，保全同名全局包 |
| [联合发布](references/private-skills.md) | `rollout` | 单机逐 Bot 先私包后规则，默认多目标试点后暂停 |
| [孵化](references/incubate-bot.md) | `orca bot create --offer` | 仅在 Bot 对话发起提议，首次接管另批 |

## 执行契约
仅人工点名时使用，支持的宿主禁用隐式触发。本包无定时任务。检查不改目标，写命令默认预演，过程中可能写私有计划、缓存或核账记录。
调用、草稿和回答均不授予写权。没有预演入口时先停在计划清单，未经明确批准不得执行。
全局安装时 `self_bot_id` 为空，脚本不会拦截自身 `SOUL.md` 的写入或回滚，不能凭探态推定有此保护。
Bot 会话调用全局包时，Agent 须在请批前和执行前用自身稳定 ID 逐一核对所有 SOUL 写入和回滚目标（含 `rollout` 展开的全部目标）。命中自身或身份不明即停写。
预演返回 `dry_run_ready` 后，核对 `plan_file` 指向的计划记录（PlanRecord），列出对象、动作、范围、差异、首次备份与恢复限制。
展示 `plan_sha256` 前 12 位，将当次明确批准绑定到完整 64 位摘要及原计划文件。
获批后复跑同一命令组与动作，仅带 `--apply --plan-file <p>` 和原有的 `--config`、`--state-dir` 路径覆盖。不得重传选择器、`--patch-stdin` 或其他选项。
现场漂移或改项必须重新预演并重新审批。按影响安排汇报详略，保留核验依据、阻塞和未决风险。

| 退出码 | 如何处理 |
| --- | --- |
| 0 | 探态核对 `config_state`。其余命令核对 `status`，区分校验 `valid`、检查 `checked`、预演 `dry_run_ready` 和执行 `verified`，逐项读回 `completed` 中的 `decision`。 |
| 0 | `canary_verified` 仅完成试点。`rolled_back` 表示自更新已退回，更新失败。`reconciled` 且 `targets` 为空仅表示核账结束，未执行新回滚。 |
| 1 | `error` 或 `stopped` 时停写，保留已完成项。根据 `error` 和返回的 `unresolved` 逐项核账，不整批盲重跑。 |
| 2 | 命令行解析器（argparse）拒绝了参数或子命令语法。核对命令后再运行。 |

## Gotchas
- 用稳定 ID 确认目标。省略选择器可能命中全部配置主机和 Bot，预演前先限定范围。
- 本包与备份、恢复按规范化的 Bot 目录共用物理锁。多锁顺序为 `run → bot → root`，改显示名或切换状态目录都不能绕过锁。
- 遇到未结意图（`pending`）先按原事务核账，禁止删锁重试。远端按环境 ID 隔离，失联后不换环境重投。
- 自更新只走 `skills sync --target-self`。脚本同步完成准备和包外替换两步，`prepared` 仅表示准备就绪。
