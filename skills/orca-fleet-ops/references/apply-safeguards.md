# 运维写入与事务救援

## 先确定可恢复范围
命令接 `fleet_ops.py`。保留原 `--config-dir` 与 `--state-dir`，核选中主机、模块开关、排除项和实际目标。
`skills-apply --dry-run` 按登记表规划全局技能及插件。`baseline-apply --dry-run` 仅规划防呆基线。
两者没有临时按名或按机缩组开关。范围不对先独立改配，缺机、路由不明、任一远端预演失败均停。
展示 changes、前像 X、预期后像 Y、配置和覆盖层、remote_plans、恢复限制与完整 plan_digest 对应的摘要前缀。
获批后同命令将 `--dry-run` 换为 `--apply --expect-plan-digest <完整64位>`。脚本锁内复算，漂移重新预演审批。
逐机核 hosts 和实际 changed_any。先前已提交的文件、主机和外部动作分开交账，失败不承诺整组自动回退。

## 按来源刹车
- local_only 不拉上游，ignored 不接管。zip 核本地归档与 sha256，github_release 核仓、版本与实际内容。目标不得落 Bot 私包。
- 有 .venv 时，普通替换须在只读覆盖层提供该机 `localVenv.<名称>` 的 rebuild 与 verify 参数数组，缺一即停。
  审核解释器与环境路径，验活不得调用付费模型。归档不搬运本地环境，重建失败核回退。
- external_command 默认关。只读覆盖层要有 enabled、完整 argv 和与登记完全一致的 affected_skills，每棵树锁 expected_tree_sha256。
  单列可执行路径、参数后果和影响全集，拒绝 shell 拼接，脚本用 shell=False。超出登记树的副作用不承诺可恢复。
- orca_bundled 核原生计划和预期树。多机目标树不同且应用版本错位报 ORCA_APP_VERSION_SKEW，退 2，先人工对齐落后机再预演。
- Windows 目录联接要求 NTFS。基线只改目录授权的目标项，按 differences 核键与格式。结构歧义、读取失败、不可保格式即停。
- 插件逐项原生更新，无旧版自动回滚。原生 3 表示需要权限，映射本包 2，当前项未改。列 updated、permission_required 与未尝试项。
  重新授权须单列扩权后果。超时、回执不明或 unknown 退 3，先核实际安装态，不重放整批。

## 退出与持久账本
| 码 | 处置 |
| --- | --- |
| 0 | dry_run_ready 仅预演，no_change 仅一致，verified_committed 才核动作结果 |
| 1 | 采集失败、写失败已验证回退或定时退回禁用，报原错与实际后果 |
| 2 | 当前动作安全刹车或参数错误，前项可能已成 |
| 3 | recovery_required 或结果不明，保现场暂停后续 |
| 42 | 仅巡检预检静默，不是写入成功 |
`transactions/<tx_id>.json` 的 decision 仅 pending、committed、aborted。CLI status 描述本次调用，不能拿来覆盖持久决定。
外部阶段单记 external_tx_id 与父交易。aborted 仍可能 partial，核 receipt。pending 会钉住 config.prev.json，不改账、不清备份。

## 按事务退回
按原机、原配置根与完整 32 位事务 ID 直接 `rollback --tx-id <id> --dry-run`，无需先重配。核 targets、record_sha256 和可用首备。
只处理可逆文件交易。已过期、已中止、无文件变化的外部交易不可借此退版。多机分别按目标机账本处理。
若当前仍为登记后像 Y 且备份为 X，明确批准后 `rollback --tx-id <id> --apply --expect-plan-digest <完整64位>`。
倒序复原并逐项核 X。手动回滚成功看 verified_committed 和 action_result 为 rolled_back，原账 decision 为 aborted，rollback_result 为 verified。
若 Y→Z、备份不符、后像缺失且无法确认原状，退 3 保留账本、备份和现场，禁止覆盖第三值 Z。
