# 巡检、唤醒与报告

## 入口与证据
下列命令接 `fleet_ops.py`，沿用同一配置和状态目录。业务只读，脚本会更新巡检状态和 HTTP 缓存。
手动 `patrol`，按 `selected_hosts` 对照 `target_count`、`sampled_count`、`facts`、`gaps`、`findings` 和 `new_unregistered`。
定时包装器用 `patrol --precheck --binding-id <id> --expect-scope-sha <sha> --expected-mode <模式>`。
三参成组来自已验真包装器。核 bindings 内记录、安装模式与执行边界，不能拿业务 plan_digest 替代边界摘要。
边界含规范解释器、脚本、配置目录、状态目录、锁根、安装身份和模式。单独手测 `patrol --precheck` 不证明定时已绑定。
只有预检进程确证 42 才静默，表示完整且干净，或无新增未登记项且发现已报告。外壳会转换返回码，不倒推业务成功。
预检 0 仍需看发现。1 或启动失败、超时、缺快照、过期、未完成或更新的崩溃记录都唤醒告警。
核 `patrol-meta.json` 的 last_run 与 `latest-patrol.json` 的 run_id、完成时间、指纹和快照摘要。失配不拿旧报告报绿。

## 报告版式
首行报本次 run_id、覆盖数/目标数、漏采机与原因，再列四栏。关闭的模块标“未启用”，未知不填正常。
- single 仅可信发现且只选 local。报本机，不列空的跨机差异。
- fleet 逐机列版本和状态，多机再列不一致。单远端按其实际身份报告。
- incomplete 或 gaps 非空优先报缺口，区分主机、字段、上游故障。保留成功样本，不能缩组宣称一致。

| 栏目 | 事实与结论 | 后续 |
| --- | --- | --- |
| 技能与插件 | 实体树、链接、来源、内置版本、插件版本和未登记项，分列上游与跨机差异 | 提议登记、迁移或锁版更新，不自动修复 |
| AI CLI | 本地版本与上游版本，paused 单列，disabled 跳过 | 指向 Settings → Agents 或原渠道 |
| 防呆基线 | 按工具列 changed、not_configured、indeterminate | 缺配置与读不出分开，列可审批同步范围 |
| Orca 设置 | 必查项及设置页，多机另比选中键 | 仅提示人工修改，不写运行中数据库 |

## 报告后才确认
确认完整结果已送达，才运行 `patrol --mark-reported --run-id <本次ID>`。不可与预检合用。
核 status 为 reported 且 ID 一致。缺口、过期、并发覆盖或摘要不符就停，不给下一轮补盖旧标记。
`seen_unregistered` 在成功确认时并入新增指纹，跨轮保留，干净轮只清 last_reported，不清该集合。
同一指纹不反复打扰，版本、主机或实体变化形成新指纹。送达失败保留待报，不手改元数据。
