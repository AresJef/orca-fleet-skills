# 运维配置与独立迁移

<!-- <<<ORCA_FLEET_MANAGED:FIRST_RUN_MD_START>>> -->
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

- 身份损坏或遇身份软链时报 `SELF_BOT_IDENTITY_CORRUPT`，运维和治理此时退出 1。立即停步，不得降级为全局安装。超时、缺字段或身份不明就暂停该包，不能当作缺配覆写。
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

### S7 第二拍逐单核对定时
跳过无定时的治理包，继续已选的备份包。首配仅处理 S6 已批准、已读回且勾选定时的子集。

**只读核单无需先预演。** 普通核单、单改后核实现网状态、入口迁移核对旧启用态、换会话续开、原目标或回执不明时，都可直接查原环境。预演未返回当前 `enabled`、断线排障或换根前人工停单时，也按此路径核实。

1. 按 S3 固定 CLI 与路由，在原环境本机运行 `orca automations list --environment local --json` 定位目标。已知唯一任务 ID 时可直接执行下一步。
2. 逐单运行 `orca automations show <id> --environment local --json`，读回当前 `enabled`。对照原绑定逐字段核实归属，包括包、脚本、身份、`binding_id`、边界、模式、投递和时段。
3. 仅核单时报告结果即止。无法核实就报未核实并停步，不把预演的启用意图当作现状，禁止用 `--apply` 探态。

**先核存量，避免重复挂单。** 按 S3 固定 CLI 与路由。运维 `schedule-apply` 和备份 `schedule` 已通过包内 `_rt06.py` 自动清点、解码并核验存量定时。日常新建或续启只走这两个入口，禁止手拼 `automations create`，无需手写内联解码脚本。
预演前对照 S6 回执与磁盘生效视图，核对规范路径、根、写者、分包主机 ID 与例外、模式和实写后果。突出差异并重新确认。续开或回执丢失时完整展示现状，重新确认对象，不能凭数量或旧勾选推断。

- 已启用且一致的单保持原状。只有唯一同源的单处于禁用状态时，才可重新验真，获批后沿用原 ID 续启。
- 仅在确证缺失且没有未决冲突时预演补建。发现重复、第三值 Z、清点不全或归属不明时立即停手。

global 一次确认可启动的 `--provider` 与唯一目标，优先用既有 `--workspace`。没有工作区时先手动，建好固定工作区后再续开。
若明确选择 `--repo` 或 `--project`（后者可带 `--host`），核实项目、执行目标和多机设置，说明每次会新建工作树。无法唯一解析就保持手动。
bot 仅走 `--bot` 目标，核名称、稳定 ID、新会话和聊天投递，排除全局参数。显式传本机时区，推荐备份 06:00、补采 18:00、巡检 10:00。

**逐单审批。** 沿用 S5 的私密渠道、卡片与摘要绑定要求。每单写明实际作用对象，包括主轮、补采或巡检，实际写根或巡检范围、主机与例外及缺口、执行身份与运行目标。
列出频率、时区、摘要前缀、启用后果和停用退路。备份还要说明首轮认领、明文实写与裁剪。请维护者逐单明确单号、最新摘要前缀，以及仅建禁用单还是验真后启用。

新单先建为禁用，再用 show 逐字段验真。默认保持禁用，只有预演包含且明确获批 `--enable-after-verify` 才启用，并再次 show 核实。
失联或不符时按同一 ID 核归属，在已批退路内尝试停用并读回。只有确证禁用才报已停，否则报未决并阻断后续单。

**单点改配后核对定时。** 边界改变须重绑，备份换根先走停单和静止检查。
`scope_boundary_changed == false` 仅表示本次改动本身不要求重绑。仍须经现网清点和读回核实已启用、模式和完整边界一致，才能报定时正常。分别报告未建、禁用、漂移或未核实。只改留存等业务项时，不因禁用或查不到定时就强制重绑。

### S8 收尾与日后单点改配
仅要求初始化时到此结束。若原请求还含业务任务，只续办只读 `patrol`、`soul check`、`skills check` 或 `backup --dry-run`，实写另批。

入口迁移先回 S2。单改用 `--patch-stdin`，仅合并原 `config.json`。对象递归合并，数组整体替换，null 是须通过类型校验的显式值。拒绝未知键，不隐式删除。
只读 `overrides.json`，不回写。列出 `overrides_shadowed_keys`，按 S5–S6 重新审批并读回，实写前重核两层配置。

边界变化以各包分节为准。运维与备份按 S7 核实定时状态和重绑边界，治理无定时，跳过此环节。
<!-- <<<ORCA_FLEET_MANAGED:FIRST_RUN_MD_END>>> -->

## 运维分节
以下命令接在 `fleet_ops.py` 后。若覆盖外置目录，预演与实写都在子命令后保留相同的 `--config-dir <目录> --state-dir <目录>`。

### 从探态到配置草稿
S2 用 `setup-scan --local-only`。S3 已有选定范围时用 `setup-scan --survey-stdin`，默认本机可用 `setup-scan`。
检查 `facts` 中的 tools、skills、bundled、plugins、profile_database 和顶层 `migration`。按 `gaps` 说明哪些事实未采到，不能填零。
转交 `survey_projection` 前按包过滤，排除未获准的远端。不能用可达名单缩减 `hosts.selected`。

S4 一起确认四个模块是否都开启、是否每天只读巡检。默认全部开启，开关只决定可用能力，不授权修复。各模块的检查与写入边界见主干模块表。
仅在发现散落实体时询问是否配完后另行整理。发现 `local_venv` 时先说明保护限制。对已装 CLI，可询问是否暂停或关闭检查，`aiCliStates` 默认 active，paused 仅列暂停，disabled 跳过。

按 `assets/defaults/config.example.json` 构造完整草稿，保留 schemaVersion、migration 和登记数组，不启用 examples。
安全基线和白名单取自同目录两份 catalog。展示 `safetyBaseline`、`orcaSettings`、`hosts.selected` 和 `hosts.exclude` 的实际值。外部命令默认关闭，`localVenv` 只在覆盖层声明。

### 选择输入并读回配置
- 仅在首配完全采纳默认样例时，直接运行 `setup-apply --dry-run`。已有配置时这样运行会报错。
- 自定义首配用 `setup-apply --answers-file <完整草稿绝对路径> --dry-run`。仅读取用户提供或明确同意保存的私有输入文件，不把摸底或问答记录写成进度文件。
- `setup-apply --patch-stdin --dry-run` 要求已有 `config.json`，首配不可用。只补原主文件已知键，例如 `{"modules":{"ai_cli":false}}`。

对照 `draft_modules`、`draft_hosts` 和生效的 `modules`、`hosts`，列出 `changed_fields` 与 `effective_sha256`。受覆盖层遮蔽的改动不能报已生效。
保存配置也会触发跨动作的旧事务备份轮换，审批前按[写入保护](apply-safeguards.md)说明恢复限制。
本分节每次预演都独立审批。获批后保持参数与输入一致，用主干的完整 64 位摘要锁替换 `--dry-run`。S6 读回生效模块、主机及外置文件，配置提交不代表已迁移或启用定时。

运维定时边界不绑定 `hosts` 或 `modules`，因此 `setup-apply` 的计划恒返回 `scope_boundary_changed: false`。更换解释器、脚本、配置目录或状态目录才属入口迁移，回 S2 核旧账。现网状态另按 S7 核实。

### S7 巡检单
`schedule-apply` 省略 `--timezone` 时默认 UTC，须显式传本机 IANA 时区。默认每天 10 点，可用 `--rrule "FREQ=DAILY;BYHOUR=11;BYMINUTE=0"` 调时。
以下示例都请求验真后启用。若仅建禁用单，从预演起就去掉 `--enable-after-verify`。

- 全局安装用 `schedule-apply --provider <代理ID> --workspace <工作区ID> --timezone <本机IANA时区> --enable-after-verify --dry-run`。
- Bot 安装用 `schedule-apply --bot <名称> --bot-id <稳定ID> --timezone <本机IANA时区> --enable-after-verify --dry-run`。

核对目标时，`schedule-apply --dry-run` 中的 `existing_id`、`binding_id` 和 `scope_sha` 用于识别任务和边界，`enable_after_verify` 仅表示本次请求意图。预演不返回存量单当前的 `enabled`。
需要确认启用态时，按共享 S7 只读执行 `list` 和 `show`，已知唯一 ID 可直接 `show`。未能核实就停步，禁止用 `--apply` 探态。

按共享 S7 逐单审批，实写后对照 `schedule`、返回状态与现网读回。未决时按原绑定核账，不删除 bindings 绕过冲突。

### 配完后另批两段迁移
仅当 skills 已开启且生效范围恰为 local 时才可迁移。多机配置须另定本机方案，不自动缩组。若覆盖层遮蔽技能或迁移状态，先停下核实。

1. 用 `skills-migrate --stage 1 --dry-run` 列出实体与链接。同名树内容不同，由用户选权威工具，可用 `--answers-file <路径>` 输入 `{"choices":{"sample":"agents"}}`，也可选 ignored。
   展示复制到 `~/.agents/skills/`、替换各工具入口和备份的后果。实体无效、须搬动 `.venv` 或 Windows 不支持 NTFS 联接时停止。获批实写后核对 `migration.stage` 为 1、实体树与链接，不重复执行第一段。
2. 若还要登记，用 `skills-migrate --stage 2 --dry-run` 复核原选择与链接。默认 local_only，可用 `--answers-file <路径>` 提供按名称索引的 registrations。
   独立审核来源与锁版信息，另行获批写入后核对 stage 为 2 和 skills 登记。中断时保留第一段，按实际阶段续办。

完成后回 S8。原请求含巡检时转[巡检报告](patrol-report.md)，用户明确要求更新或回滚时转[写入保护](apply-safeguards.md)，单独预演和审批。
