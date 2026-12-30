# 备份、补采与告警

## 先核对当前根

沿用原配置和状态路径运行 `bot_backup.py status`。核对 `backup_root_state`、`status`、`in_flight` 和 `pending_commit`。返回的 `last_run` 是整个分区账本，最近一轮看 `last_run.last_run`。无记录不能认定已备份。
对照写者、主机覆盖和时钟。认领资产、空根判定及留存默认值见[配置与定时](setup-and-schedule.md)「备份分节」。遇 `ROOT_SYNC_CONFLICT` 先停冲突的同步写入，核清来源，禁止覆盖状态表。同卷私有暂存区 `tools/.obb-staging` 不手工清扫。

## 人工备份与补采

运行 `backup --dry-run` 会读取源文件和元数据。按 `boundary`、`settings`、`hosts`、`bots` 和 `current_writer` 核对实际对象，再查 `collected`、`alerts` 和 `verified_clean`。
只补选定主机时用 `backup --catchup-only --hosts <ID1> <ID2> --dry-run`。只可选配置内主机，长期范围不变。已有当日成功记录的主机可跳过，欠账、上轮未完成或待提交时须重新核查。手动补采退出 42 且 `shortcut: true` 时，明确告诉用户没有新增快照，不可静默。

两种认领都只限人工逐项明批，禁止带入定时。用稳定 ID 核对归属，不用显示名代替。

- 有效异主表须先确认原写者和定时都已停写。说明接管会改变持久归属，独立运行 `backup --claim-writer --dry-run`。
- 目录标识 `slug` 冲突时先核历史、实际 Bot ID 和将被替换的映射，再用 `backup --claim-slug <slug=BotID> --dry-run`。多项重复该参数，不能重复占用标识或 ID。

列出本次范围、明文落点、接管、未结提交重放和裁剪风险。按[主干执行契约](../SKILL.md)审批并实写。摘要锁定授权范围与策略，实采仍会重读源文件。
实写后复跑 `status`，逐 Bot 对照状态表里的 `bundle`、镜像和快照。`collected` 只说明采集结果。分别报告成功、跳过、未决及最后全覆盖时间（`last_run.clocks.last_full_coverage_ok_at`），不可用单次成功掩盖缺机。

## 脚本如何采集和发布

- 控制器实写全程持有同根非阻塞运行租约，忙时停止，不写新 `last-run.json`。在根锁下读表并释放，再按物理 Bot 锁实采，最后取根锁串行提交。
- 脚本只选目标运行时当前 profile 的本地注册项，排除转列，检查 ID 和名称唯一性。源端冻结五根时扫描路径、正文和定时元数据。远端在单会话内保留内存副本，需传输的文件按 16 MiB 分页读取。控制端拼回后校验大小和 SHA-256，复扫文件、工具和任务。
- 脚本用预写日志（WAL）记录各 Bot 的提交进度。内容变化才新建快照，发布并读回 `status.json` 后才裁剪已验证的旧档。个别 Bot 失败时，其他 Bot 仍可能已发布。

## 遇到缺口时如何处理

- 离线宽限从上次成功或首次离线起算，宽限内仍列为未覆盖，期满告警。主机消失或采集故障立即报告。断页、校验失败或远端清尾未证实都列为缺口。
- 敏感命中时停该 Bot，只报脱敏定位，不回显正文。二进制例外内容变更须重新审批。缺 `SOUL.md`、云端占位、链接或身份不明时不强采。
- 遇 `BOT_PENDING_INTENT_PRESENT` 跳过该 Bot，保留健康项。按 `bot_<sha16>.pending.json` 的 `manifest_path` 转治理核账。远端若只返回错误码和 `slug`，须在原机核事务清单。
- 留有 `pending-commit.json` 时先核原根、写者、表摘要和各 Bot 状态。核清后按原配置重新预演备份，获批后由脚本重放。若镜像修复未决、保留档无法验证，或现场既非原态 X 也非预期态 Y（第三值 Z），保留现场、旧档和日志，不换根、不拔盘。

## 定时监督与对账

仅已批包装器可调用 `precheck --binding-id <id> --expect-scope-sha <sha> --expected-mode <模式>`，补采另带 `--catchup-only`。这是实写，不传业务计划摘要。脚本核对当前绑定、根、写者、安装身份和启用态。

父进程给子进程 240 秒工作、8 秒自清，再留 15 秒清尾。它从 `precheck-runs/<run_id>.json` 定位分区，按 `active-sessions/<run_id>.json` 只清本轮确切句柄。
子进程须退出 42，同轮账本须已完成、`ok: true`、告警为空、`verified_clean: true`，且未超时、清尾已证实。只有父进程退出 42 并返回 `verified: true` 才静默。条件未满足时父进程退出 1，缺回执、超时或异常都要告警。

脚本按定时 ID 查 `automations runs`，每页 20 条，最多 10 页共 200 条，对照最近 32 条回执和 `reconcile_cursors`。不跨在途单推进游标，手动成功不能填补定时回执。

| 告警 | 核账方向 |
| --- | --- |
| `UNVERIFIED_SCHEDULED_RUN` | 查超时、错误和执行窗口内是否仅有一条对应回执。包装器静默对应 `skipped_precheck` 和退出 1，唤醒后完成对应 `completed` 和退出 0，勿与父进程退出码混用。 |
| `RECONCILE_CURSOR_EVICTED` | 查旧游标是否已不在可见历史中，或到达分页上限后仍有未核记录。 |
| `SCHEDULE_GAP` | 距上次定时成功时钟已超过 26 小时，核对启用态、运行历史和主机可用性。 |

核账后回[主干](../SKILL.md)「执行契约」按退出码汇报。配置、换根或定时异常转[配置与定时](setup-and-schedule.md)，明确要求救援时转[独立恢复](restore-and-rollback.md)。
