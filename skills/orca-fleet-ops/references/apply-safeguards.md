# 运维写入与事务救援

## 先向维护者展示可恢复范围
以下命令接在 `fleet_ops.py` 后，保留原 `--config-dir` 与 `--state-dir`。明确要求回滚时直接按下文原事务核账，无需重配。
更新前核对选中主机、模块开关、排除项和实际目标。`skills-apply --dry-run` 按登记表规划全局技能及插件，`baseline-apply --dry-run` 只规划防呆基线。
两者均不能临时按名或按机缩小范围。范围不对先转[配置向导](setup-wizard.md) S8 独立改配。缺机、路由不明或任一远端预演失败时停止。

向维护者展示 `changes`、变更前原态 X、计划预期态 Y、配置和覆盖层、`remote_plans`、恢复限制及本次 `plan_digest` 前 12 位。
只有当次对象、动作与范围明确获批后，才在相同命令中把 `--dry-run` 换成 `--apply --expect-plan-digest <完整64位>`。计划或配置漂移须重新预演和审批。

## 旧事务备份如何轮换
每次有文件改动的事务提交成功后，脚本都会自动轮换同一状态目录下所有已提交、未过期的非外部事务备份。`setup-apply`、`skills-migrate`、`skills-apply` 和 `baseline-apply` 等动作共用一个队列。
按创建时间保留最新 5 笔、原目录含 `.venv` 的最新 2 笔，以及发生后像冲突的事务和同一目标更早的事务链。其余事务逐笔校验备份，通过后先在账本标记 `expired=true`，再删除备份文件或目录。按原 ID 回滚过期事务会报 `No reversible transaction` 并退出 2。

预演和正常提交回执都不列出淘汰清单。即使只保存配置或做日常更新，审批前也须向维护者说明跨动作轮换可能使旧回滚点失效。
若维护者仍需保留指定回滚点或留存边界不明，停在预演，先按旧事务 ID 核账。维护者明确接受正常轮换后，才可按当次审批范围实写。

## 哪些来源必须停写
- `local_only` 不拉上游，`ignored` 不接管。对 `zip` 核对本地归档与 sha256，对 `github_release` 核对仓库、版本与实际内容。目标不得落入 Bot 私包。
- 普通替换涉及 `.venv` 时，该机只读覆盖层的 `localVenv.<名称>` 必须同时提供 rebuild 和 verify 参数数组，缺一即停。
  核实解释器与环境路径，验活不得调用付费模型。归档不搬运本地环境，重建失败要核对回退结果。
- `external_command` 默认关闭。只读覆盖层须显式开启 enabled，给出完整 argv 和与登记完全一致的 affected_skills，每棵树都要锁定 `expected_tree_sha256`。
  单列可执行路径、参数后果和全部影响对象，拒绝 shell 拼接，脚本以 `shell=False` 执行。登记树外的副作用无法保证恢复。
- 对 `orca_bundled` 核对原生计划和预期树。同一项在多机的 `bundled_digests`（内置内容摘要）不一致时，更新预演报 `ORCA_APP_VERSION_SKEW` 并退出 2。另行核对实际 Orca App 版本号和哪台主机落后，人工对齐后再预演。
- Windows 目录联接要求 NTFS。基线只改目录授权的目标项，按 `differences` 核对键与格式。结构有歧义、读取失败或无法保留格式时停止。
- 插件逐项原生更新，不能自动退回旧版。原生命令退出 3 表示需要权限，本包映射为 2，当前项未改。列出 `updated`、`permission_required` 和未尝试项，重新授权前单列扩权后果。
  若超时、回执不明或结果为 `unknown`，本包退出 3。先人工核对实际安装状态，不重放整批。

## 脚本自动校验与回退
实写时脚本持有状态锁与技能根目录的内核文件锁，重新构建计划，核对完整摘要和配置快照。文件事务写入失败时，脚本尝试按账本恢复并验证原态。
回退只覆盖可逆文件事务。逐机核对 `hosts` 和实际 `changed_any`，分别报告已提交的文件、主机和外部动作，不能承诺整组自动回退。

## 按退出码核账
| 码 | Agent 的处置 |
| --- | --- |
| 0 | `dry_run_ready` 仅预演，`no_change` 仅表示一致。只有 `verified_committed` 才按提交核对动作结果。 |
| 1 | 区分采集失败、写失败后已验证回退和定时退回禁用，报告原错与实际后果。 |
| 2 | 当前动作触发安全刹车或参数错误，检查前项是否已生效。 |
| 3 | 出现 `recovery_required` 或结果不明时，保留现场，暂停后续动作并人工核账。 |
| 42 | 仅表示巡检预检可静默，不代表写入成功。 |

若回执含 `retention_warning`，单独报告轮换异常，按旧 `tx_id` 核对过期标记与实际备份。即使退出 0 且返回 `verified_committed`，也不能据此承诺旧回滚点仍可用。

`transactions/<tx_id>.json` 的 `decision` 只取 `pending`、`committed` 或 `aborted`。CLI 的 `status` 仅描述本次调用，不能覆盖持久决定。
外部阶段单独记录 `external_tx_id` 与父交易。即使已 `aborted` 也可能有 `partial`，须核对 `receipt`。未结事务会占用 `config.prev.json`，不得改账或清理备份。

## 按原事务回滚
在原机、原配置根与状态目录，用完整 32 位 `tx_id` 运行 `rollback --tx-id <id> --dry-run`。核对 `targets`、`record_sha256` 和可用的首次备份。多机分别按目标机账本处理。
只处理可逆文件事务。已过期、已中止或没有文件变化的外部交易不能借此退版。

若目标仍为登记后像 Y 且备份为 X，明确获批后运行 `rollback --tx-id <id> --apply --expect-plan-digest <完整64位>`。脚本倒序复原并逐项验证 X。
确认手动回滚成功须同时核实本次 `status` 为 `verified_committed`、`action_result` 为 `rolled_back`，原账 `decision` 为 `aborted`、`rollback_result` 为 `verified`。

若外部改动使目标既非 X 也非 Y，就出现了第三值 Z（`Post-image conflict`）。发生 Y→Z、备份不符或后像缺失且无法确认原状时，退出 3 并返回 `recovery_required`，保留账本、备份和现场，禁止覆盖 Z。核账前不得继续写入。
写后需要巡检复验时，转[巡检报告](patrol-report.md)核实新一轮覆盖和差异。
