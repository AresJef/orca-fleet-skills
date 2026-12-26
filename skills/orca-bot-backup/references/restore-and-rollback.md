# 孤立恢复与回退

## 救援入口
不依赖主包、配置或 ready。验活 Python 3.9+，Windows 跳 WindowsApps，macOS 无 CLT 跳 /usr/bin/python3。
仅对真实候选绝对路径运行 `"<python>" -I -B -S -c "import sys; print(sys.executable,sys.version); sys.exit(sys.version_info < (3,9))"`，失败暂停。
使用已核可信来源的单文件 restore_bot.py，先对照可信 SHA-256。根内 tools 的校验文件用于核一致性，无法单独证明来源可信。
下列命令用绝对路径，替换占位符并按宿主转义。先停目标写入，核目标物理目录和身份，不碰正在换包的 Bot。

## 纯内存预演
`"<python>" -I -B "<restore_bot.py>" --source "<源>" --target "<目标>" --dry-run`
源可为 `latest/<slug>` 镜像目录、`snapshots/<名称>.tar.gz` 快照，或独立可信 .tar.gz。源和目标不得重叠，目标父目录须已存在。
根内镜像须与 status.json 的 bundle 及文件集合一致，快照须命中唯一登记摘要。独立归档另核来源及外部摘要，不借移出根绕过坏表。
归档检查 bundle.json 首项、成员集合、大小、权限与哈希，不直接解包。路径穿越、链接、大小写或 Unicode 冲突、超长路径均停。
仅可还原 SOUL.md、MEMORY.md、memory、skills、config。AGENTS.md、CLAUDE.md、bot.json 永不覆写，恢复文件不等于注册新 Bot。
预演不建目标、事务或锁。核 files、applied 为 false、restore_plan_sha，展示来源、目标、现有冲突、恢复范围和退路。
默认任一计划路径已有文件就停。`--force` 允许覆盖也会放宽目标 Bot ID 检查，先独立确认身份、跨 Bot 后果与旧文件备份，再带该选项重新预演。
不自动删除目标额外文件。需要干净副本时优先选空目标，不能擅自清空原目录。

## 明批实写与失败恢复
绑定当前计划完整 64 位 restore_plan_sha，获批后保留相同源、目标及选项，把 `--dry-run` 换成 `--apply --expect-plan-sha <完整64位>`。
实写先取物理 Bot 锁，根内源再取根锁，不取运行租约。遇 pending 先按原事务核账。计划改变退 2，重新预演审批。
非空覆盖先在同卷私有 `.orca-restore-tx-<id>` 保存原文件 X 与 manifest.json，逐文件重核前像、原子替换并验后像 Y。
成功看退出 0、applied 为 true、transaction 路径及目标复核。保留事务目录以供追查，不能把它当快照输入。
异常按反序处理已改项。仍为 Y 才还原核过的 X，原先不存在才移除本轮新增文件。已是 X 不动。
出现第三值 Z 绝不覆盖，THIRD_VALUE、BACKUP_CHANGED、ROLLBACK_FAILED 或进程中断保留现场逐项核账。错误退 1 不证明已回滚。
无独立回滚子命令，不能盲重跑强制恢复。人工修复另列文件清单、证据和审批。

## 仅恢复自动化
对已注册目标加 `--automations-only` 单独预演。只核自动化，不写五根。检查目标 bot.json、原任务、actions 和 needs_review，避免公开含提示正文的回执。
按本机 list/show 核同一 Bot，重名冲突停。带预检、字段缺失或非新会话投递聊天的任务留人工复核。
仅对获批缺失项由恢复器建禁用单并逐单 show，不启用、不手拼创建。已有匹配项保留，另核实际启用态。
中断可能部分建成，先按原 ID 核现网，再重新预演缺项。备份与巡检的受管定时回各包配置阶段单独验真。
