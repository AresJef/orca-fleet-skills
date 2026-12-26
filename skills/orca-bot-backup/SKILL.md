---
name: orca-bot-backup
description: "用于 Bot 五根备份、补采、告警与独立恢复。Back up and restore Bots, not for global ops or private skill deployment. 全局运维归 orca-fleet-ops，私包治理归 orca-bot-governance。高危写盘、配置、定时仅人工点名，调用本身不授权写盘。"
metadata:
  short-description: "备份 Bot 固定五根，核对告警和定时，支持独立恢复。"
  version: "1.0.0"
---

# Orca Bot 备份与恢复

先跳过 Windows 的 WindowsApps 假桩，macOS 无 CLT 跳过 `/usr/bin/python3`。验活 Python 3.9+ 绝对路径后才运行 `"<python>" -I -B "<skill-dir>/scripts/bot_backup.py"`，下文省略此前缀。
普通请求在解释器未验活时先读配置附件的第 0 步，验活后用 `discover --local-only` 核本包三态。已配直接办理，缺配转配置附件，blocked 停写核账。续核已有定时优先走配置的 S7。
显式恢复优先直达独立 `restore_bot.py`，无需已安装主包、首配或 ready。只使用可信脚本绝对路径。

| 入口 | 后果 |
| --- | --- |
| `discover`、`status` | 查本机配置、主机或当前根账本 |
| `setup-apply`、`schedule` | 保存配置与挂定时分别审批 |
| `backup` | 人工预演或按摘要实采，可限定补采 |
| `precheck` | 已批定时的真实备份与监督，不能用来试跑 |

## 每阶段只读一份
- 首配、改配、换根及续开定时读[配置与定时](references/setup-and-schedule.md)。
- 手动备份、补采、写者接管或告警读[备份与告警](references/backup-and-alerts.md)。
- 救援、恢复与冲突回退读[独立恢复](references/restore-and-rollback.md)。

## 执行契约
仅人工点名，支持的宿主禁隐式触发。人工写入口默认预演，展示目标、明文暴露、覆盖和恢复限制。调用与向导回答不授权。
当次明确批准后保留输入，以 `--apply --expect-plan-sha <完整64位>` 锁 `plan_sha256`，恢复改用 `restore_plan_sha`。漂移重演重批。
只备 `SOUL.md`、`MEMORY.md`、`memory`、`skills`、`config`。缺 SOUL 停该 Bot，托管文件不覆写，双扫不可关。

## Gotchas
- 按安装根解析脚本，状态目录不能改变锁身份。严格 `run < bot < root`，控制器全程持同根运行租约，实采持物理 Bot 锁，根锁只短持。
- 恢复不取 run，实写先 bot 再按需 root。锁忙或未结意图不删锁、不抢占，持久写者不能用 local 代替。
- 根第 0 层只按名称识别五项资产及冲突，其他条目不取属性、不打开、不下钻、不记录。
- status.json、latest、snapshots、tools、README.md 全缺才是空根。已有镜像缺表保现场，异主先核停写再另批接管。
- 只有受监督预检确证 42 才静默，超时、异常、缺回执都告警。换根先批停旧单、逐单读回并确认旧根静止。
