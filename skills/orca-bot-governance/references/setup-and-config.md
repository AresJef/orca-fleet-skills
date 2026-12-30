# 治理配置与来源

<!-- <<<ORCA_FLEET_MANAGED:FIRST_RUN_CORE_START>>> -->
## 首次配置、续开与改配

| 场景 | 从哪里开始，办完去哪里 |
| --- | --- |
| 用户明确要求救援 | 直达 S0，转本包救援流程。 |
| 仅验活 Python | 读 S1，验活后回本包 `SKILL.md` 探态，或继续 S2。 |
| 首次配置 | 按 S2–S6 保存并读回，勾选定时的运维与备份转 S7，其余转 S8。 |
| 续开或核对定时 | 运维与备份直达各自 S7，完成后转 S8。治理没有定时，跳过此项。 |
| 日后单点改配 | 直达 S8，按本包分节预演并重新审批。 |

### S0 先看原意图
显式救援优先，无需首配或等到 `ready`。按 S1 验活后，运维按原事务 ID 核账回滚，治理的 `rollback`、`cleanup-backups` 和独立恢复工具 `restore_bot.py` 各走自己的预演与审批。
核对身份、路径与摘要。若目标被外部改成既非变更前原态 X 也非计划预期态 Y 的第三方状态（第三值 Z / `THIRD_VALUE`），保留现场，禁止覆盖。
只有 `orca-fleet-ops` 和 `orca-bot-backup` 在各自的 S7 续开或核对定时，无需先首配或通过 `ready` 探态。对象不明时只查不改。`orca-bot-governance` 无定时，跳过此环节。

### S1 第 0 步先用系统工具找 Python
对候选绝对路径运行 `"<python>" -I -B -S -c "import sys; print(sys.executable,sys.version); sys.exit(sys.version_info < (3,9))"`。
PowerShell 用调用运算符 `&`。仅当退出 0 且输出真实解释器路径和 3.9+ 版本时，才规范化该路径，复验后固定使用。

- macOS 先运行 `xcode-select -p >/dev/null 2>&1`。未装 CLT 时跳过 `/usr/bin/python3`，包括查找命令或链接指回的假桩。
  查 `command -v python3` 和 Homebrew 安装目录。确认缺失且有 brew 时才请批 `brew install python`。
- Windows 用 `Get-Command py,python,python3 -CommandType Application -All`，排除 `*\WindowsApps\*`。
  按绝对路径依次试启动器加 `-3`、python、python3。后续用返回的真实解释器，不能再按裸名调用。
  确认缺失且有 winget 时请批 `winget install -e --id Python.Python.3.12 --scope user`。
  安装后从注册表合并 Machine 与 User 的路径，刷新当前 `$env:Path`，或直接查找 `%LOCALAPPDATA%\Programs\Python\Python3*\python.exe`，重新过滤并复验。
- Linux 查 `command -v python3 python`。需要安装时，确认 apt 或 dnf 的候选版本达标，展示该机精确安装命令并请批。

安装器成功不能代替验活。没有安装渠道、用户拒装或复验失败时，给出 https://www.python.org/downloads/ 后暂停。

### S2 仅探已注册的确切包名
**先排除入口迁移。** 更换解释器、脚本、配置目录或状态目录时，先按旧入口和旧路径核对配置及旧分区未结状态。旧入口或旧账不明就停写核账。
只有 `orca-fleet-ops` 和 `orca-bot-backup` 按各自 S7 核对旧绑定及原启用态，重绑须独立审批。`orca-bot-governance` 无定时，跳过此环节。
按新入口重算实际对象与边界，展示新旧差异并单独请批迁移。即使新目录为空、探态为 `absent` 或配置补丁返回 `scope_boundary_changed == false`，也不能跳过核对或改按首装处理。
停旧单须明确获批，逐单停用并读回。备份换根须走备份分节的完整五步，确认旧根静止后才能切换。

从注册表定位包内 `scripts`，禁止扫描兄弟目录。本机探态不建锁。三包均须解析 stdout JSON 中的 `config_state` 与 `blocked_reason`。备份在阻塞时仍输出有效 JSON，不能仅凭退出 1 判为脚本崩溃。

| 包与本机探态命令 | `blocked` 退出码 | 核账依据 |
| --- | --- | --- |
| 运维 `fleet_ops.py setup-scan --local-only` | 0 | 事务 `decision` 及被未结事务占用的 `config.prev.json` |
| 治理 `gov.py setup scan --local-only` | 0 | TxManifest 终态、双账及前后像 |
| 备份 `bot_backup.py discover --local-only` | 1 | 配置读回、根状态及未结提交 |

核对 `package`、`install_mode`、`config_path`、`os_platform`、`host_timezone`、`orca_available`、`current_worktree`、`existing_workspaces`、`installed_providers`。
分开验证身份、安装根和配置位置。按命令行、环境变量、自动推导的优先级列出配置、状态和固定锁目录。

- 身份损坏或遇身份软链时报 `SELF_BOT_IDENTITY_CORRUPT`，不得降级为全局安装。超时、缺字段或身份不明就暂停该包，不能当作缺配覆写。
- `blocked` 时保留现场，列出未结事务、损坏、权限或覆盖冲突等原因并核账。无关包异常不阻断当前包，也不催配。
- `ready` 时直接办理原请求，单改走 S8。有效配置可以没有历史事务。
- `absent` 时只联配同一 `install_mode` 下缺配的包。跨形态并存只提示，不扩大用户已定范围。仅当同形态至少两包缺配且范围未定时，做一次联配范围确认，推荐一次配完，也可只配当前包。

按运维、治理、备份的顺序处理入选包，每阶段只读对应附件。

### S3 主机范围确认与一次摸底
所有阶段调用 Orca CLI 前都要剥离 `ORCA_ENVIRONMENT`、`ORCA_PAIRING_CODE`、`ORCA_REMOTE_PAIRING`，固定已核验的构建，失败不换构建。可路由命令显式传 `--environment local` 或目标环境 ID。
在本机运行 `orca host list --json`，枚举时不带路由参数。仅保留 local 和 environment，按 ID 去重，排除 SSH 和 WSL。平台为 unknown 时用 `orca host name --environment <id>` 刷新，仍未知就暂停该机。

只有发现结果可信且只选本机时才隐藏多机问题。单远端或发现失败都不能推断为仅有本机。
过滤后有多台且范围未定时，一次确认选择全部在线机（推荐）还是手选，允许分包例外。分开记录批准范围和本轮可达范围，离线机列为缺口，不能取交集改写原选择。

仅在入选在线远端的 `hostId=local` 工作树按上述路由只读执行 S1 的验活检查。超时或没有工作树时标待核，不能推定缺 Python。
确认缺失时逐台标红，推荐跳过并记录缺口。也可暂停，或逐台取得精确安装命令的明确批准后安装并复验，禁止静默修改远端。

队首包摸底一次，后续按需通过 `--survey-stdin` 在内存中传递白名单脱敏 JSON，不经 /tmp 中转，不写向导进度文件。
可传 `hosts`（id、kind、platform、online）及 `selected_hosts`、`unreachable_hosts` 的 ID 列表等环境事实。不得传 Bot 原行、specialty 或未脱敏正文。
运维不代查 Bot。备份的 discover 不开远端终端，选根后另验。投影丢失时只重扫本地，若选机意愿丢失，重新确认主机范围。

### S4 合并配置问题
用用户的语言合并询问入选包的模块、模板源和明文备份绝对目录，每日巡检和备份可一起问。**备份位置不能用“全按推荐”代填。**
已探明的事实免问，只在条件满足时追问。列全默认值，允许当场修改后重新预演。

- global 的外置配置不在 Bot 备份五根内。POSIX 按 XDG 定位，Windows 使用 APPDATA 与 LOCALAPPDATA。
- bot 模式附稳定 ID、路径和摘要前缀。说明所选 Bot 的 `<bot-home>/config/<pkg>/` 随五根入备，state 不入备。

### S5 第一拍只批准保存配置
逐包实际运行 `--dry-run`。联合确认单按包列出实际作用对象、路径、主机与缺口、差异、默认值、被遮蔽项、风险及恢复限制。保存不授权迁移、备份或挂定时。换根还须明确批准停哪些旧单。
两拍均按当次动作与获批子集授权，每节或每单展示摘要前 12 位，绑定完整 64 位。调用、口头偏好、草稿、旧回复或含糊评论均不授权。改项或漂移须重新预演和审批。

审批界面独立于安装形态。终端用编号展示同一清单，请维护者明确批准保存的节号及最新摘要前缀。
Bot 在维护者任务正文展示全单，附紧凑的 `Needs you` 卡，绑定维护者、任务、活跃问题与计划版本。两拍卡片都写明待决事项，按需组织现状、影响、推荐和附件，不能省略本拍安全信息。外部群聊或非维护者线程不展示完整路径，转私密审批。

### S6 按批准范围顺次保存
只写获批子集，逐包独立执行和读回。

1. 运维核对 `plan_digest` 与 `verified_committed`。`no_change` 仅说明一致，`dry_run_ready` 仅表示预演完成。
2. 治理核对 PlanRecord 的 `plan_sha256`，实写仅消费 `--apply --plan-file <p>`，复核完成项与生效视图。
3. 备份用 `--expect-plan-sha` 锁定 `plan_sha256`，复核根和写者。

首个失败即停，保留前面已正常生效的配置。分别报告已生效、失败或未决、尚未配置的包。续配时重新探态，不重放已完成的包。

### S8 收尾与日后单点改配
仅要求初始化时到此结束。若原请求还含业务任务，只续办只读 `patrol`、`soul check`、`skills check` 或 `backup --dry-run`，实写另批。

入口迁移先回 S2。单改用 `--patch-stdin`，仅合并原 `config.json`。对象递归合并，数组整体替换，null 是须通过类型校验的显式值。拒绝未知键，不隐式删除。
只读 `overrides.json`，不回写。列出 `overrides_shadowed_keys`，按 S5–S6 重新审批并读回，实写前重核两层配置。

边界变化以各包分节为准。只有 `orca-fleet-ops` 和 `orca-bot-backup` 按各自 S7 核对定时，边界改变须重绑，备份换根先走停单和静止检查。`orca-bot-governance` 无定时，跳过此环节。
`scope_boundary_changed == false` 仅表示本次改动本身不要求重绑。仍须经现网清点和读回核实已启用、模式和完整边界一致，才能报定时正常。分别报告未建、禁用、漂移或未核实。只改留存等业务项时，不因禁用或查不到定时就强制重绑。
<!-- <<<ORCA_FLEET_MANAGED:FIRST_RUN_CORE_END>>> -->

## 治理分节
仅手动，无定时。S7 跳过治理，继续已选的 backup。下列命令接 `gov.py`，自定义路径始终保留 `--config <config.json路径> --state-dir <目录>`。

### 四档配置
1. 自动用 `setup scan --local-only` 核身份、配置、工作区与代理。队首 `setup scan` 返回 survey 和本机 bots ID，复用用 `setup scan --survey-stdin`。
   不把 bots 混入投影。Bot 模式单独确认 self_bot_id，不能把当前 Bot 列为规则写入对象。
2. 只必问模板来源。A 官方公开 orca-bot-templates（推荐），B 本地目录或 Git，C 双源。
   官方 registry.json 当前仅两区 base，optionalSkills 只提示，不能据此推导可装私包。examples 排除。
3. 选 B/C 才收模板路径或仓、引用和子目录。需要私包才问 skillSources 及可执行文件意图。
   每源 id 唯一。type 为 local 用绝对 path，git 用本地仓绝对 path 与 ref，github 用公开 repo（owner/repo）与 ref。
   可选 subdir 为安全相对路径。模板根需 registry.json，私包根需 SKILL.md 或含各包的直接子目录。
   重名模板按 `templateOverrides.<id>` 锁全体来源与胜者，如 `{"base":{"from":["official","local"],"use":"local"}}`，不能按顺序猜。
   私包可列 exec_files 的包内相对路径，空数组明确不赋执行意图。核 contract.requiredFiles、strictFileSet 与 forbidGlobalCollision。
4. 透明列 hosts、defaultTemplate、canary、minCliVersions 与各来源。默认 base、私包源空、试点先行、版本下限空。
   日后同步默认 `--sections all`，排除 OVERLAY 和 profile=custom。试点暂停适用于多 Bot rollout。

### 第一拍与单点改配
以 assets/config.example.json 为字段参考，_examples 只示例。首配采用原默认可用 `config apply --dry-run`。
自选或单点用 `config apply --patch-stdin --dry-run`，输入如 `{"hosts":["local"],"canary":true}`。替换来源数组须给完整列表。
核 dry_run_ready、base 与 effective、遮蔽、范围变化、targets 及私有 plan_file。保存来源不代表模板或私包已验真。
审批绑定完整 plan_sha256，获批后 `config apply --apply --plan-file <p>`，不再传补丁、目标或标准输入。
只认 verified 与 completed 的 committed 或核实一致的 no_change。复查主文件、只读覆盖层和 `setup scan --local-only`。
若 stopped，列 completed 和 unresolved，按原 tx_id 转救援。损坏配置不以样例覆写。
