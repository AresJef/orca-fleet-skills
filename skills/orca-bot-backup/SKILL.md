---
name: orca-bot-backup
description: "仅人工点名时备份 Bot 五根、补采、核对告警与定时或独立恢复。Back up and restore Bots, check alerts and schedules. Not for global ops or private skill deployment. 全局运维归 orca-fleet-ops，私包治理归 orca-bot-governance。调用不授权写盘。"
metadata:
  short-description: "备份 Bot 固定五根，补采并核对告警与定时，支持独立恢复。"
  version: "1.1.0"
---

# Orca Bot 备份与恢复

显式恢复直达[独立恢复](references/restore-and-rollback.md)，用可信的单文件 `restore_bot.py` 验证来源并预演，无需主包、首配或 `ready`。
主包从注册安装根定位脚本。尚未验活 Python 3.9+ 时先读[配置与定时](references/setup-and-schedule.md) S1，跳过 Windows 的 WindowsApps 假桩和 macOS 缺少 CLT 时的 `/usr/bin/python3`。
固定已验活的解释器绝对路径。下文和附件的主包命令均接在 `"<python>" -I -B "<skill-dir>/scripts/bot_backup.py"` 后。

续开或核对定时直达配置与定时 S7。普通请求先运行 `discover --local-only`，始终解析 stdout JSON 的 `config_state` 与 `blocked_reason`。
- `ready` 时直接办理原请求。
- `absent` 时转配置与定时 S2，先排除入口迁移，再决定是否首配。
- `blocked` 时退出 1，仍有有效 JSON。停写并报告 `blocked_reason`，核对配置、根和未结提交。缺字段时也要停步。

## 每阶段只读一份
按当前任务选择附件，切换阶段时重新选择。若对应附件缺失、与主干规则冲突或对象和状态有任何不明，停在受影响的动作前，报告缺口，不凭记忆猜参数或授权。

| 任务与附件 | 入口 | 操作边界 |
| --- | --- | --- |
| [首配、改配、换根与定时](references/setup-and-schedule.md) | `discover`、`setup-apply`、`schedule` | 保存配置与挂定时分开审批 |
| [状态、备份、补采与接管](references/backup-and-alerts.md) | `status`、`backup` | 先查当前根账本，认领仅限人工逐项批准 |
| [定时监督与告警](references/backup-and-alerts.md) | `precheck` | 仅已批定时运行，会真实备份，禁止试跑 |
| [救援与回退](references/restore-and-rollback.md) | `restore_bot.py` | 文件与普通自动化分开预演和审批 |

## 执行契约
仅人工点名时使用，支持的宿主禁用隐式触发。人工写入口默认预演，展示当次对象、动作、范围、明文暴露、覆盖和恢复限制。调用和回答均不授权写盘。
明确获批后保留原输入和选项，把 `--dry-run` 换为 `--apply --expect-plan-sha <完整64位>`。主包绑定 `plan_sha256`，独立恢复绑定 `restore_plan_sha`。改项或漂移须重新预演和审批。
只备份 `SOUL.md`、`MEMORY.md`、`memory`、`skills`、`config`。缺 `SOUL.md` 时停该 Bot，托管文件不覆写，源端和控制端双扫不可关闭。
按影响安排汇报详略，列清核验依据、覆盖缺口和未决风险。

| 主包退出码 | 如何处理 |
| --- | --- |
| 0 | 探态区分 `ready` 与 `absent`。`status` 只返回账本，预演核 `plan_sha256`，备份完成时无告警。 |
| 0 | `setup-apply` 提交核 `verified_committed`。`schedule` 按回执区分 `enabled_verified` 和 `disabled_verified`。 |
| 10 | 备份预演或实写有告警。逐条报告 `alerts`、`collected` 与 `verified_clean`。预演仍须核对回执中的 `plan_sha256` 和告警清单。实写可能部分成功，仅实写后复跑 `status` 核实发布结果。 |
| 42 | 只有受监督的 `precheck` 同时返回 `verified: true` 才可静默。手动 `backup --catchup-only` 当日已覆盖且无告警或待提交时，核 `shortcut: true`，向用户报告没有新增快照。 |
| 1 | 失败或受阻。探态先查 `blocked` 的 JSON。`schedule --apply` 仍须读 `receipt`，区分 `disabled_reverted` 与 `outcome_unknown`。`precheck` 未满足静默条件必须告警。 |
| 2 | argparse 参数语法错误，或遇 `PLAN_CHANGED`、`WRITER_CONFLICT`、`SLUG_CONFLICT`。停写核对参数、计划和归属，纠正后重新预演审批。 |

独立恢复器退出 0 时核对 `applied` 和文件实写的 `transaction`。参数错误或 `PLAN_CHANGED` 退出 2，其余故障退出 1。退出 1 不证明已回滚，按独立恢复附件核账。

## Gotchas
- 锁序严格为 `run < bot < root`。恢复不取 `run`，先锁物理 Bot，再按需取根锁。换状态目录不能绕过锁，锁忙或有未结意图时不删锁、不抢占。
- 持久写者不能用 `local` 代替。备份根第 0 层仅按名称识别五项资产及冲突，对无关项不取属性、不打开、不下钻、不记录。
- 五项全缺才是空根。`MISSING_STATUS_TABLE` 时即使预演成功也要停步保留现场。异主先确认原写者停写，再另批接管。
- 换根先批准停用旧单，逐单读回并确认旧根静止。同根运行租约无法排除跨根并发。
