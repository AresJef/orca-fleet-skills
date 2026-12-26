---
name: orca-fleet-ops
description: "用于巡检全局 Skills、插件、AI CLI 版本、工具防呆基线与 Orca 设置，受控迁移、更新和回滚。Fleet patrol and global skill maintenance, not for CLI upgrades. 不用于私包（orca-bot-governance）或备份（orca-bot-backup）。高危写盘、配置、定时仅人工点名，调用本身不授权写盘。"
metadata:
  short-description: "巡检全局技能、扩展、版本、基线和设置，按审批维护与回滚。"
  version: "1.0.0"
---

# Orca 单机与多机运维

先跳过 Windows 的 WindowsApps 假桩，macOS 无 CLT 跳过 `/usr/bin/python3`。验活 Python 3.9+ 绝对路径后才运行 `"<python>" -I -B "<skill-dir>/scripts/fleet_ops.py"`，下文省略此前缀。
解释器尚未验活时先读配置附件的第 0 步。普通请求先用 `setup-scan --local-only` 核本包三态。已配直接办理，缺配转配置附件，blocked 停写核账。显式回滚优先走写入保护，续核已有定时优先走向导的 S7。
可信发现且仅选择本机时只做本机体检，跳过跨机比较及远端连接。多机叠加一致性检查，缺机、超时、读不到字段报覆盖不全。

| 模块 | 本机与多机检查 | 动作边界 |
| --- | --- | --- |
| `modules.skills` | 全局实体、链接、上游、内置技能与插件 | 可迁移与锁版更新，插件不自动退版，不动 Bot 私包 |
| `modules.ai_cli` | 已装 CLI 与上游版本 | 只读提醒，指向 Settings → Agents 或原渠道，不猜安装命令 |
| `modules.safety_baseline` | 工具安全、限额与隔离配置 | 可保格式同步和回滚 |
| `modules.orca_settings` | 安全必查项，多机加选中白名单 | 只报设置页与差异，禁止写 profile-state.db |

## 每阶段只读一份
- 首配、单点改配、两段迁移或续开定时读[配置向导](references/setup-wizard.md)。
- 手动巡检、定时唤醒和报告确认读[巡检报告](references/patrol-report.md)。
- 更新、刹车和按事务救援读[写入保护](references/apply-safeguards.md)，回滚先核账，不强制重配。

## 执行契约
`setup-scan` 探态，`patrol` 只读业务，定时仅 `patrol --precheck`。巡检仍更新状态与缓存。
`setup-apply`、`schedule-apply`、`skills-migrate`、`skills-apply`、`baseline-apply`、`rollback` 默认预演。
仅人工点名，支持的宿主禁隐式触发。展示对象、实际差异与恢复限制，答题、草稿和调用均不授权。
当前计划获批后以 `--apply --expect-plan-digest <完整64位>` 锁 `plan_digest`，漂移重演重批。
0 看 status 区分预演、一致与提交。1 采集失败或已验证退回。2 安全刹车，核前项。3 未决保现场。42 仅预检静默。

## Gotchas
- 从注册安装根解析脚本，不能拼当前目录。主机枚举本机无路由参数，清除 `ORCA_ENVIRONMENT`、`ORCA_PAIRING_CODE`、`ORCA_REMOTE_PAIRING`。
- 可路由操作显式 `--environment local` 或目标 ID，就地操作仅在已核机运行。Linux 外部终端用 orca-ide，排除 GNOME 朗读器，选定构建失败不回退。
- 多机内置版本错位先停，缺 localVenv 契约不替换 .venv，外部命令默认关闭。远端只清本会话精确句柄与文件，不按时龄扫。
