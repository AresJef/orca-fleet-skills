# 备份、补采与告警

## 先读状态
以下接 `bot_backup.py`。保持原配置与状态路径，`status` 核 backup_root_state、status、in_flight、pending_commit。
返回的 last_run 是整个分区账本，实际最近一轮看 `last_run.last_run`。无记录不等于已备份。核时钟、主机覆盖与写者。
仅 status.json、latest、snapshots、tools、README.md 属本包。根第 0 层只按名称比冲突标记，不探 .archive、.sync 等无关项。
遇 ROOT_SYNC_CONFLICT 先停同步冲突写入并核来源，禁止覆盖状态表。tools/.obb-staging 是同卷私有暂存，不手工清扫。
五项全缺才能初始化。已有镜像缺表保留现场查原分区，不能用接管修复。异主根优先另选位置。

## 人工备份
`backup --dry-run` 仅预演，读取源文件与元数据。核 boundary、settings、hosts、bots、current_writer、collected、alerts 和 verified_clean。
`backup --catchup-only --hosts <ID1> <ID2> --dry-run` 只补配置范围内选定主机。当天已有成功覆盖可略过，欠账、上轮未完成或待提交须重新核。
无告警且无需工作可返回 42 和 shortcut，不能报新增快照。选机不改长期范围，不以单次成功掩盖缺机。
- 异主有效表先确证原写者和定时都停写，说明持久归属转移，再独立 `backup --claim-writer --dry-run`。
- slug 冲突核历史、实际 Bot ID 与可能替换的映射，再 `backup --claim-slug <slug=BotID> --dry-run`。多项重复此参数，不重复占用。
- 两种认领仅限人工，当次逐项明批，定时不得带入。严禁把显示名当稳定 ID。
列出本次范围、明文落点、接管、待提交重放与裁剪风险，绑定完整 plan_sha256。获批保留全部选项，把预演开关换为 `--apply --expect-plan-sha <完整64位>`。
摘要锁定授权范围与策略，实际采集仍会重读源。实写后再次 status，逐 Bot 对照表中 bundle、镜像和快照，不能用 collected 代替发布结果。

## 采集与提交
同根运行租约全程非阻塞，忙则停，不写新 last-run.json。根锁下读表，释放后按物理 Bot 锁实采，再取根锁串行提交。
核当前 profile、ID 和名称唯一，仅保留目标运行时本地注册行，排除转列。源端冻结五根时扫描路径、正文和定时元数据，控制端验大小、哈希并复扫文件、工具及任务。
敏感命中拦截该 Bot，告警只列脱敏定位，不回显正文。二进制仅允许明确审过的合法文件以 relPath 和 sha256 精确成对豁免，内容变更重新审批。
缺 SOUL、云端占位、链接、身份不明或 `bot_<sha16>.pending.json` 均不强采。未结意图跳过该 Bot，保留健康项，按 manifest_path 转治理核账。远端可能仅返回 BOT_PENDING_INTENT_PRESENT 与 slug，须在原机核对事务清单。
远端复用单会话内存冻结副本，单文件按 16 MiB 偏移分页，拼回核大小与 SHA-256。断页、校验失败或清尾未证实都列缺口。
离线从上次成功或首次离线起默认宽限 72h，宽限内也标未覆盖。超期告警，主机消失、采集故障不等宽限。
默认最多 4 机并读。内容变化才新增快照，默认保留 30 天内与最近 10 份并集，最多 60 份，状态表发布读回后才裁剪已验证旧档。
提交中断保留 pending-commit.json，核原根、写者、表摘要和每 Bot 状态，按原配置重新预演获批后由脚本重放。
镜像修复待定、保留档不可验证或第三值冲突先保日志和旧档，不删日志、不换根、不拔盘。

## 定时监督与对账
仅已批包装器运行 `precheck --binding-id <id> --expect-scope-sha <sha> --expected-mode <模式>`，补采另带 `--catchup-only`。
这是实写。核当前绑定、写者、根、身份及启用态，不能传业务计划摘要。父进程监督子进程，工作 240 秒、自清 8 秒、父清尾 15 秒。
用 `precheck-runs/<run_id>.json` 找分区，按本轮精确句柄清尾。仅子进程 42、同轮完成且 ok、空告警、verified_clean 和时限均过才静默。
按定时 ID 分页核 automations runs，每页 20，最多 10 页，对照最近 32 条回执和 reconcile_cursors。在途单不能当已结。
UNVERIFIED_SCHEDULED_RUN、RECONCILE_CURSOR_EVICTED 或 SCHEDULE_GAP 要查失败、游标断档或距上次定时成功超过 26 小时的原因。
人工 0 核预演或实际结果，10 表示有告警且可能部分成功，1 查故障，2 查参数、计划或归属冲突。监督父进程不满足静默条件即告警。
分别报本轮成功、跳过、未决和最后全覆盖时间，不能用手动成功填补定时回执。
