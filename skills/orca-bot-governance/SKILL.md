---
name: orca-bot-governance
description: "用于校验和同步 Bot SOUL、私有技能、孵化与事务救援。Govern Bot rules and private skills, not for global skills or backups. 全局归 orca-fleet-ops，备份归 orca-bot-backup。套件高危写盘、配置、定时仅人工点名，调用本身不授权写盘。本包无定时。"
metadata:
  short-description: "手动校验、同步 Bot 规则与私包，支持孵化、回滚和清理。"
  version: "1.0.0"
---

# Orca Bot 规则与私包治理

先跳过 Windows 的 WindowsApps 假桩，macOS 无 CLT 跳过 `/usr/bin/python3`。验活 Python 3.9+ 绝对路径后才运行 `"<python>" -I -B "<skill-dir>/scripts/gov.py"`，下文省略此前缀。
普通请求在解释器未验活时先读配置附件的第 0 步，验活后用 `setup scan --local-only` 核本包三态。已配直接办理，缺配转配置附件，blocked 停写核账。
本包仅手动治理，零定时。显式 `rollback` 或 `cleanup-backups` 先于配置加载直达救援，不要求 ready。

| 任务 | 入口 | 范围 |
| --- | --- | --- |
| 配置 | `setup scan`、`config apply` | 外置主配置与只读覆盖层 |
| 规则 | `soul validate`、`soul check`、`soul sync`、`soul adopt`、`soul tag` | 动态分区模板，禁止写自身 SOUL.md |
| 私包 | `skills check`、`skills sync`、`skills uninstall` | 目标 Bot 私有 skills，保全同名全局包 |
| 联合发布 | `rollout` | 单机，先私包后规则，默认试点后暂停 |

## 每阶段只读一份
- 首配或单点改配读[来源与配置](references/setup-and-config.md)。
- 模板、区段、接管与标记读[规则治理](references/soul-governance.md)。
- 私包、联合发布、自更新及任何事务救援读[私包与救援](references/private-skills.md)。
- 从创建提议到首次接管读[孵化](references/incubate-bot.md)。

## 执行契约
仅人工点名，支持的宿主禁隐式触发。检查不改目标，写命令默认预演，可能写私有计划、缓存或核账记录。
核 PlanRecord 的对象、动作、范围、首备与限制，绑定完整 64 位 `plan_sha256`。调用、草稿和回答不授写权。
逐次明批后同命令仅带 `--apply --plan-file <p>`，保留相同外置路径参数，禁止重传选择器或补丁。漂移重演。
0 还要核 status 与逐项 decision，试点、退回不算全成。error 或 stopped 退 1，参数错误可退 2，停后项保留已完成项。

## Gotchas
- 用注册安装根与稳定 ID，坏 bot.json 不降级全局。改显示名、切状态目录都不能绕过物理 Bot 锁。
- 备份、恢复和本包共用规范 Bot 目录锁，遇 pending 先按事务核账，不能删锁重试。
- 本包自更新仅 `skills sync --target-self`，脚本同步执行准备与包外替换两步，准备完成不代表更新成功。
- 默认可能命中全部配置主机与 Bot，先限定范围。远端按环境 ID 隔离，失联先追查原事务。
