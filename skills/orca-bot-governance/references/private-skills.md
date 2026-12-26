# 私包、联合发布与事务救援

## 救援优先
下列接 `gov.py`。即使主配置或覆盖层损坏也先走原外置路径与原身份的救援预演，不先运行普通健康门或重配。
- `rollback --tx-id <完整ID> --dry-run` 检查原 TxManifest、首备、前后像、Bot 身份、引用及同名全局树。ID 为 32 位十六进制。
- `cleanup-backups --tx-id <完整ID> --dry-run` 只清指定历史备份和相关账，撤销后将失去退路。省略 ID 可能枚举全部，优先逐项指定。
  离线或目标路径已易主时核 offline 和原历史归属，不能借清理改现任 Bot。未结、夹杂未知文件就停。
- 远端失联先按原环境和 tx_id 追查。救援预演会对 remote_intent 调内部 tx_status，核目标、计划、前后像和远端现值，可能更新本地账。
  远端无记录也须证实前像未动，清理丢回执须核对应清理凭据。reconciled 且无目标仅说明核账结束，不算执行了新回滚。
  失联、清单不符或第三值 Z 继续保留意图，绝不换环境重投。
- 普通两步换包中断时核 pending、direction、live、displaced、staged。首改名后 live 为空，仅按已核方向从对应槽位复原 X。
  由 rollback 计划接管可识别状态，明批后锁内复验、恢复并清意图。不认识的组合或 Z 停手，不手删 pending。
- 审批规则同下。`rollback --apply --plan-file <p>` 核 rolled_back，`cleanup-backups --apply --plan-file <p>` 核 cleaned。

## 先查再选
`skills check --host <环境ID> --bot <BotID>` 核 checked、targets、unregistered_installed 和同名遮蔽。未登记只提示，不自动接管。
私包源可为本地目录、本地 Git 或公开 GitHub。核版本、子目录、大小写唯一名、文件哈希及 exec_files。检查元数据不等于完整安装验真。
`skills sync --host <环境ID> --bot <BotID> --skill <名称> --dry-run` 只同步登记包，核必备文件、严格文件集和预期内容。
`skills uninstall --host <环境ID> --bot <BotID> --skill <名称> --dry-run` 要求明确单包，先查整份 SOUL.md 的依赖。
R04 覆盖区外、目录、具体文件和执行引用，POSIX 还验执行位。优先先迁移引用，确需断引用才单列影响并带 `--allow-referenced` 重演审批。
核 global_shadow_warning 和 global_untouched，不动同名全局包。合同禁止冲突时直接停。无差异按 no_change 核实，不冒充提交。
普通换包优先原子交换。Windows 可走两步，其他平台缺原子支持时只有接受短暂无 live 的窗口后才带 `--allow-two-step-swap` 重演。

## 单机双波 Canary
`rollout --host <环境ID> --bot <试点ID,其余ID> --skill <名称> --template <模板ID> --dry-run` 仅一台主机。
按 targets 实际顺序核首个 Bot，逐 Bot 先私包后规则，预演模拟变更后的引用。顺序不符先停。禁止把自身规则列入。
canary 开启且多目标时，第一波获批执行后核 canary_verified 与 completed。复验试点，再独立审批 remaining 的新摘要与 plan_file。
第二波 `rollout --apply --plan-file <剩余计划路径>`。只有事先明确放弃试点才在预演加 `--all-at-once`，列明扩大后果。

## 同步两步自更新
仅 Bot 私有安装位置有效。`skills sync --target-self --dry-run` 只选本机自身治理包，不加 Bot 选择器。核完整源树与辅助脚本。
获批后 `skills sync --apply --plan-file <p>` 同步完成两步，不能后台另起或手工重复调用内部入口。
1. 锁内保留首备，准备同卷 .tmp-obg-stage、TxManifest 和包外 replace.py，核哈希后释锁。prepared 还未完成。
2. 辅助程序另取物理 Bot 锁，登记 pending，验 X 与 Y，再移 live 到 .old、新树到 live。仅瞬时占用有界退避。
   新版后检失败由已钉旧版核 .old=X 和 live=Y 再退回，复验 X。锁内核双账终态，提交后清暂存，清 pending 后释锁。
   第二次改名失败会核 .old=X、new=Y 后尝试回迁。若仍失败，停写并核原事务、首备与两树，仅当 live 缺席才将 .old 改回 live。
   从复原的原包按上方同一 ID 预演并审批 rollback。锁内仅接受 live=X，核双账 rolled_back、pending 已清和健康状态。
   仅辅助程序自删失败单报清理警告。rolled_back 即使退出 0 仍是更新失败，双账不一致或第三值保现场。

## 通用审批与读回
核 dry_run_ready、对象、动作、差异、恢复限制及完整 plan_sha256，逐次明批。实写用相同命令组与动作，仅附 `--apply --plan-file <p>` 和原路径覆盖。
核 verified、completed 每项 decision、tx_id 和私包全局保护。stopped 列已完成、当前不明及后续未触及，按 unresolved 核账，不整批重试。
