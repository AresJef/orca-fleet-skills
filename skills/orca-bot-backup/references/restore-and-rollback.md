# 孤立恢复与回退

## 独立救援入口

仅人工点名时使用。单文件 `restore_bot.py` 无需主包、配置向导或 `ready`。先对照可信来源的 SHA-256 核验脚本。根内 `tools` 的校验文件只能核一致性，不能单独证明来源可信。
跳过 Windows 的 WindowsApps 假桩。macOS 缺少 CLT 时跳过 `/usr/bin/python3` 及指向它的链接。仅对真实候选绝对路径运行以下命令，PowerShell 在命令前加 `&`。

`"<python>" -I -B -S -c "import sys; print(sys.executable,sys.version); sys.exit(sys.version_info < (3,9))"`

只有退出 0 且确认返回真实 Python 3.9+ 路径和版本时才继续。固定已验活的解释器，以下占位符换成绝对路径并按宿主转义。先确认目标已停写，核实物理目录和 Bot 身份。正在换包、来源不明或证据不全时停步报告。

## 纯内存预演

`"<python>" -I -B "<restore_bot.py>" --source "<源>" --target "<目标>" --dry-run`

预演和实写都可用 `--archive` 或 `--latest` 代替 `--source`，用 `--target-dir` 代替 `--target`。目标父目录必须已存在。目标不得与源重叠，使用根内源时还须与整个备份根隔离。

- 根内 `latest/<slug>` 镜像的 `bundle`、文件集合和内容须与 `status.json` 一致。`snapshots/<名称>.tar.gz` 快照须命中唯一登记摘要。独立可信的 `.tar.gz` 另核来源和外部摘要，禁止移出根绕过坏表。
- 恢复器核查归档首项 `bundle.json`、成员集合、大小、权限与哈希。不要直接解包。遇路径穿越、链接、大小写或 Unicode 冲突、超长路径均停。
- 只还原 `SOUL.md`、`MEMORY.md`、`memory`、`skills`、`config`，缺 `SOUL.md` 时停止。`AGENTS.md`、`CLAUDE.md`、`bot.json` 永不覆写。恢复文件不会注册新 Bot，也不删除额外文件。需要干净副本时优先选空目标，不清空原目录。

文件恢复默认遇任一计划文件已存在就停。`--force` 允许覆盖，也会放宽目标 Bot ID 检查。先独立确认身份、跨 Bot 影响和旧文件备份，再带该选项重新预演。
预演不建目标、事务或锁。退出 0 时核对文件数 `files`、`applied: false` 和 `restore_plan_sha`。展示来源、目标、明文暴露、覆盖冲突、恢复范围与退路。

## 明批实写与失败回退

调用和回答均不授权写盘。当次对象、动作与范围明确获批后，保留相同源、目标和全部选项，将 `--dry-run` 换为 `--apply --expect-plan-sha <完整64位restore_plan_sha>`。
恢复器不取 `run`，先锁物理 Bot，根内源再取根锁。锁忙或遇未结意图时停步核对原事务，不删锁、不抢占。参数语法错误或 `PLAN_CHANGED` 退出 2，核清后重新预演审批。

文件实写时，`restore_files` 在锁根同级的私有状态目录 `restore/` 下新建 `.orca-restore-tx-<id>`。若跨卷或该目录与目标重叠，改在目标父目录下创建。事务目录保存 `manifest.json` 和将被覆盖的原文件 X。脚本逐项重核原态，原子替换，再验证预期态 Y。
成功须核对退出 0、`applied: true` 和 JSON 的 `transaction` 路径，逐项复核目标。保留事务目录供追查，不可当作快照输入。

写入异常时脚本尝试逆序回退。已是 X 的文件不动。仅当目标仍为 Y 时，才还原校验过的 X，或在原文件不存在时移除本轮新建文件。
若外部改动使目标既非 X 也非 Y（第三值 Z），禁止覆盖。遇 `THIRD_VALUE`、`BACKUP_CHANGED`、`ROLLBACK_FAILED` 或进程中断，立即保留现场和事务目录，对照清单逐项核账。其余故障退出 1，**退出 1 不证明已回滚**。没有独立回滚子命令，禁止盲重跑 `--force`。人工修复另列文件清单和证据请批。

仅恢复文件时复核完成即可结案。若还需恢复普通自动化，另走下节。受管定时须回各包配置向导 S7 单独验真重挂，备份用主包的 `setup-and-schedule.md`。缺相应包时暂停挂单。

## 仅恢复普通自动化

已注册目标必须有包含合法 `name` 和 `id` 的 `bot.json`，本机 Orca CLI 必须可用。在上述预演命令中另加 `--automations-only`。该模式只核对和补建任务，`files` 为 0，不写五根，也不创建 `transaction` 事务目录。

恢复器用本机 `list` 和逐单 `show` 核对同一 Bot。核对 `bot_id`、`actions` 与 `needs_review`，不得公开含提示正文的回执。`needs_review` 仅筛选备份源中带 `precheck`、必要字段不全或不符合 `runsIn=new` 和 `resultsTo=chat` 的任务，交人工复核。清单损坏或重名冲突时停步。

现网同名项只按 Bot ID、名称、提示、规则和时区匹配。即使 `actions` 和 `needs_review` 均为空，也须逐单用 `show` 另核实际启用态、`precheck`、会话方式 `runsIn` 和投递方式 `resultsTo`。新建后也按这四项复核回执。有差异交人工复核，不宣称完全匹配，不自动覆写。
已有匹配项保持不动。仅对缺失项按本次摘要获批实写，保留 `--automations-only`，由恢复器创建禁用单并逐单 `show` 验真。不手拼创建，不启用。中断可能已部分建成，先按原 ID 核对现网，再重新预演缺项。完成后报告已核实的禁用单和待复核项。
