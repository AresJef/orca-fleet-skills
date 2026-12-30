# 巡检、唤醒与报告

## 先确认是哪一次巡检
下列命令接在 `fleet_ops.py` 后，沿用同一配置和状态目录。巡检只读业务数据，脚本仍会更新巡检状态和 HTTP 缓存。
手动运行 `patrol`，按 `selected_hosts` 对照 `target_count`、`sampled_count`、`facts`、`gaps`、`findings` 和 `new_unregistered`。

定时包装器调用 `patrol --precheck --binding-id <id> --expect-scope-sha <sha> --expected-mode <模式>`。
三个参数成组取自已验真的包装器。对照 bindings 记录核实安装身份、模式和执行边界，包括规范化的解释器、脚本、配置目录、状态目录与锁根。
业务 `plan_digest` 不能代替边界摘要。单独手测 `patrol --precheck` 也不能证明定时已绑定。

## 判断是否需要唤醒
`_rt06.py` 生成的包装壳把预检退出码转换为 Orca 的唤醒信号。

- 只有预检在时限内确证退出 42，包装壳才退出 1，让 Orca 跳过唤醒。这表示覆盖完整，且本轮干净，或没有新增未登记项且相同发现已报告。
- 其余情况包装壳退出 0，触发唤醒。预检本身退出 0 仍要查看发现，退出 1、启动失败或超时都须告警。不能从包装壳的 0 推断巡检成功。

唤醒后，对照 `patrol-meta.json` 的 `last_run` 与 `latest-patrol.json`，核实 `run_id`、完成时间、指纹和快照摘要。缺快照、过期、未完成、记录不符或有更新的崩溃记录时告警，不能拿旧报告宣称正常。

## 按风险组织报告
先交代本次 `run_id`、覆盖数与目标数、漏采机及原因。若状态为 `incomplete` 或 `gaps` 非空，优先说明主机、字段或上游故障，保留成功样本，不得缩小范围宣称一致。
仅在发现可信且只选 local 时按 `single` 报本机，省略空的跨机比较。`fleet` 逐机列版本和状态，多机再列不一致。单远端按实际身份报告。

保留以下四栏事实，按异常与风险决定顺序和详略。关闭的模块标为未启用，未知项不能报正常。

| 栏目 | 必含事实和可建议的动作 |
| --- | --- |
| 技能与插件 | 列出实体树、链接、来源、内置内容摘要、插件版本和未登记项，分开说明上游与跨机差异。同一项在多机的 `bundled_digests` 不一致时，巡检记录 `ORCA_APP_VERSION_SKEW`，实际 Orca App 版本号和哪台主机落后须另核。可提议登记、迁移或锁版更新，不自动修复。 |
| AI CLI | 对比本机与上游版本，单列 paused，跳过 disabled。升级指向 Settings → Agents 或原渠道。 |
| 防呆基线 | 按工具列出 changed、not_configured、indeterminate，分清缺配置与读不出，指出可审批的同步范围。 |
| Orca 设置 | 说明必查项和对应设置页，多机另比选中键。仅提示人工修改，禁止写 `profile-state.db`。 |

## 送达后确认
确认完整结果已送达，才运行 `patrol --mark-reported --run-id <本次ID>`，不能与预检合用。核实 `status` 为 `reported` 且 ID 一致。
若有缺口、过期、并发覆盖或摘要不符就停止，不能把旧标记补到下一轮。送达失败时保留待报状态，不手改元数据。

确认成功后，脚本把新增指纹并入跨轮保留的 `seen_unregistered`，避免反复打扰。干净轮只清 `last_reported`，版本、主机或实体变化会形成新指纹。
若检出差异且维护者要求修复或更新，转[写入保护](apply-safeguards.md)预演。需要改配或迁移时转[配置向导](setup-wizard.md)。
