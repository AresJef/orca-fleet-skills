---
name: orca-fleet-ops
description: "巡检全局 Skills、插件、AI CLI 版本、工具防呆基线与 Orca 设置，按审批迁移、更新和回滚。Fleet patrol and global skill maintenance, not for CLI upgrades, Bot private skills, or backups. 不升级 CLI，不管 Bot 私包或备份。高危写盘、配置、定时仅人工点名，调用本身不授权写盘。"
metadata:
  short-description: "巡检全局技能、扩展、版本、基线和设置，按审批维护与回滚。"
  version: "1.1.0"
---

# Orca 单机与多机运维

从注册安装根定位脚本。若尚未验活 Python 3.9+，先按配置向导 S1 排除 WindowsApps 和 macOS 缺少 CLT 时的假桩。
固定已验活的绝对路径，以下命令均接在 `"<python>" -I -B "<skill-dir>/scripts/fleet_ops.py"` 后。

显式回滚直接按原事务走写入保护，续开或核对定时直达配置向导 S7。普通请求先运行 `setup-scan --local-only`，按 JSON 的 `config_state` 分流。
- `ready` 表示已有有效配置，按原请求办理。
- `absent` 表示缺配，转配置向导 S2，先排除入口迁移。
- `blocked` 即使退出 0 也要停写，报告 `blocked_reason` 并核账。
- 若 `bot.json` 损坏等身份问题导致 `SELF_BOT_IDENTITY_CORRUPT`，脚本退出 1，输出不含 `config_state`。立即停步，禁止降级为全局安装。

只有发现结果可信且仅选本机时才跳过跨机比较和远端连接。多机还要检查一致性，缺机、超时或字段不可读时报告覆盖不全。

| 模块 | 检查范围 | 动作边界 |
| --- | --- | --- |
| `modules.skills` | 全局实体、链接、上游、内置技能与插件 | 可迁移和锁版更新，插件不自动退版，不动 Bot 私包 |
| `modules.ai_cli` | 已装 CLI 与上游版本 | 只读提醒，指向 Settings → Agents 或原渠道，不猜安装命令 |
| `modules.safety_baseline` | 工具安全、限额与隔离配置 | 可保格式同步和回滚 |
| `modules.orca_settings` | 安全必查项，多机另查选中的白名单项 | 只报设置页与差异，禁止写 `profile-state.db` |

## 每阶段只读一份
- 首配、单点改配、两段迁移或续开定时读[配置向导](references/setup-wizard.md)。
- 手动巡检、定时唤醒和报告确认读[巡检报告](references/patrol-report.md)。
- 更新、判断是否停写或按事务救援读[写入保护](references/apply-safeguards.md)。

若对应附件缺失、与主干规则冲突或对象和状态有任何不明，停在受影响的动作前，报告缺口，不凭记忆猜参数或授权。

## 执行契约
`patrol` 只读业务数据，仍更新状态与缓存。定时只运行 `patrol --precheck`。
高危动作仅限人工点名，支持的宿主禁用隐式触发。`setup-apply`、`schedule-apply`、`skills-migrate`、`skills-apply`、`baseline-apply`、`rollback` 默认预演。
凡有文件改动，提交成功后都会自动轮换并删除同一状态目录中超出保留范围的旧事务备份，审批前须按[写入保护](references/apply-safeguards.md)告知维护者。
展示当次对象、动作、范围、实际差异与恢复限制。调用、答题和草稿均不授权。明确获批后用 `--apply --expect-plan-digest <完整64位>` 锁定 `plan_digest`，漂移须重新预演和审批。

| 退出码 | 如何处理 |
| --- | --- |
| 0 | 读取返回状态，区分探态、巡检、预演、一致和已提交。 |
| 1 | 报告采集失败或已验证的回退，核对实际影响。 |
| 2 | 参数有误或触发安全刹车，停止当前动作并核对前项。 |
| 3 | 结果未决，保留现场，暂停后续动作并人工核账。 |
| 42 | 仅巡检预检可静默。 |

## Gotchas
- 枚举主机时不带路由参数，可路由操作显式传 `--environment local` 或目标 ID。就地操作只在已核主机执行。
- Linux 外部终端用 `orca-ide`，排除 GNOME 朗读器。按向导 S3 隔离环境，固定构建失败后不换构建。
- 多机内置版本错位先停。缺 `localVenv` 契约不替换含 `.venv` 的树，外部命令默认关闭。远端只清本会话的确切句柄和文件，不按时龄清扫。
