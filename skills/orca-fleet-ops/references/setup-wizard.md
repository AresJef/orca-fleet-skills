# 运维配置与独立迁移

<!-- <<<ORCA_FLEET_MANAGED:FIRST_RUN_MD_START>>> -->
## 首次配置、续开与改配

### S0 先看原意图
显式救援优先。验活解释器后，治理的 `rollback`、`cleanup-backups` 和独立 `restore_bot.py` 直接走各自预演与审批。
核身份、路径、摘要，保护第三值。救援无需首配或 `ready`，运维事务按原 ID 核账回滚。
续开或核对定时直达 S7，无需首配或 `ready`。对象不明只查不改。

### S1 第 0 步先用系统工具找 Python
按真实候选绝对路径运行 `"<python>" -I -B -S -c "import sys; print(sys.executable,sys.version); sys.exit(sys.version_info < (3,9))"`。
PowerShell 用调用运算符 `&`。只认退出 0 且输出真实解释器和 3.9+，规范化后复验，后续固定此路径。
- macOS 先 `xcode-select -p >/dev/null 2>&1`。无 CLT 跳过 `/usr/bin/python3`，包括命令查找或链接指回的假桩。
  查 `command -v python3` 和 Homebrew 安装目录，确缺且有 brew 才请批 `brew install python`。
- Windows 用 `Get-Command py,python,python3 -CommandType Application -All`，排除 `*\WindowsApps\*`。
  按绝对路径依次试启动器加 `-3`、python、python3，后续用返回的真实解释器，不能再按裸名调用。
  确缺且有 winget 时请批 `winget install -e --id Python.Python.3.12 --scope user`。
  装后从注册表 Machine 与 User 合并刷新当前 `$env:Path`，或直探 `%LOCALAPPDATA%\Programs\Python\Python3*\python.exe`，重新过滤复验。
- Linux 查 `command -v python3 python`，确认 apt 或 dnf 的候选版本达标，展示该机精确安装命令请批。
无渠道、拒装或复验失败，给 https://www.python.org/downloads/ 后暂停。安装器成功不代替验活。

### S2 仅探已注册的确切包名
换 Python、配置目录或状态目录属迁移。先按旧入口和旧路径核配置、旧分区未结状态，按 S7 查旧绑定及原启用态。
旧入口或旧账不明即停写核账。再按新入口重算实际对象与边界，对照新旧差异。新目录空、`absent` 或补丁返回 false 均不免核、不转首装。
迁移另批。停旧单须明批、逐单停用读回。备份先核旧根静止，换根走完整五步。重绑独立走 S7，gov 跳过定时。
从注册表定位包内 scripts，禁扫兄弟目录。探态限本机，不建锁。
- `orca-fleet-ops` 用 `fleet_ops.py setup-scan --local-only`，核事务 decision 与被钉住的 config.prev.json。
- `orca-bot-governance` 用 `gov.py setup scan --local-only`，核 TxManifest 终态、双账及前后像。
- `orca-bot-backup` 用 `bot_backup.py discover --local-only`，核配置读回、根状态及未结提交。
核 `package, install_mode, config_path, config_state, blocked_reason, os_platform, host_timezone`，
以及 `orca_available, current_worktree, existing_workspaces, installed_providers`。分核身份、安装根与配置位置。按命令行、环境变量、自动推导顺序列配置、状态和固定锁目录。
身份损坏或软链报 SELF_BOT_IDENTITY_CORRUPT，不降级全局。未结、损坏、权限或覆盖冲突按 `blocked` 保现场，列原因并核账。
超时、缺字段、身份不明也停该包，不当 `absent` 覆写。无历史事务的有效配置可为 `ready`。
已配直办，单改走 S8。无关包异常不阻断、不催配。
缺配仅联动同 `install_mode` 的 absent 包。跨形态并存只提示，用户已定范围则不扩。
仅同形态缺配至少两包且范围未明时问 Q0 “一次全配完（推荐），还是先只配当前一个？”
按 ops → gov → backup 排队，每阶段只读对应附件。

### S3 先选主机范围 H，再摸底一次
C1 先剥 `ORCA_ENVIRONMENT`、`ORCA_PAIRING_CODE`、`ORCA_REMOTE_PAIRING`，固定已核 Orca，失败不换构建。
本机无路由参数跑 `orca host list --json`，只留 local/environment，按 ID 去重，排 SSH 和 WSL。
平台 unknown 用 `orca host name --environment <id>` 刷新，仍未知停该机。可路由操作显式传 `--environment local` 或目标 ID。
仅可信发现且只选本机才隐藏多机题。过滤后多于一台、范围未明，先问一次 H “全部在线机（推荐）还是手选？可分包例外。”
分记批准范围与本轮可达范围，离线留缺口，不以交集覆盖原选择。单远端或发现失败不算真单机。
仅在所选在线远端的 `hostId=local` 工作树用 C1 只读复用 S1。超时或无工作树记待核，不推定缺 Python。
确缺逐台标红，选跳过记缺口（推荐）、逐台明批精确安装命令后复验或暂停。禁止静默改远端。
队首包一次摸底，按需喂 `--survey-stdin`，仅内存传白名单脱敏 JSON，零 /tmp 中转、零向导进度文件。
可传 `hosts`（id、kind、platform、online）、`selected_hosts` 与 `unreachable_hosts` 的 ID 列表等环境事实。
不传 Bot 原行、specialty 或未脱敏正文。ops 不代查 Bot，backup 的 discover 不开远端终端，选根后另验。
投影丢失仅重扫本地，选机意愿丢失重问 H。

### S4 合并问，S5 第一拍确认，S6 顺次保存
感知项免问，合并必问，按条件追加，列全默认值，可当场修改并重演。
按入选包问模块、模板源、明文备份绝对目录。每日巡检与备份合一题，备份位置不能用“全按推荐”代填。
随用户语言用大白话。global 说明全局外置配置不在 Bot 备份五根内，POSIX 用 XDG，Windows 用 APPDATA 与 LOCALAPPDATA。
bot 在括号附稳定 ID、路径和摘要前缀，说明所选 Bot 的 `<bot-home>/config/<pkg>/` 随五根入备，state 不入备。
逐包真实 `--dry-run`，联合确认单分节列对象、路径、主机与缺口、差异、默认、遮蔽、风险及恢复限制。
每节展示摘要前 12 位，绑定完整 64 位。第一拍只保存配置，不迁移、不备份、不挂定时。换根另含明确停单审批。
界面与安装形态独立。Bot 在维护者正文直出全单，附一张紧凑 `Needs you` 卡，绑定维护者、任务、活跃问题和计划版本。
外部群聊或非维护者线程不露完整路径，转私密审批。终端编号列同单，要求回复“批准保存第几节＋最新摘要前缀”。
每拍独立绑定动作与子集。调用、口头偏好、草稿、旧回复、含糊评论都不授权，改项或漂移重演重批。
只对获批子集按 ops → gov → backup 独立实写、逐包读回。
- ops 核 `plan_digest` 与 `verified_committed`。`no_change` 仅核一致，`dry_run_ready` 仅预演。
- gov 核 PlanRecord 的 `plan_sha256`，实写仅消费 `--apply --plan-file <p>`，复核完成项与生效视图。
- backup 核 `plan_sha256`，用 `--expect-plan-sha` 锁定并复核根和写者。
首个失败即停，保留健康前包，报“已生效 / 失败或未决 / 尚未配”。续配重新探态，不重放前包。

### S7 第二拍逐单核对定时
gov 零定时，跳过该包继续 backup。首配只推进 S6 已批、读回且勾选的子集。
预演前比对 S6 回执与磁盘生效视图，核规范路径、根、写者、分包主机 ID 与例外、模式和实写后果。
差异高亮重确认，回执丢失或续开则完整展示现状重新确认对象，不凭数量或旧勾选推断。
新建前或断线重入，先经 C1 在原环境跑 `orca automations list --environment local --json`，
逐单 `orca automations show <id> --environment local --json`，用包内 `_rt06.py` 的 decode_rt06_wrapper 解码，核包、脚本、身份、binding_id、边界、模式、投递和时段。
一致已启保留，唯一同源禁用重验获批按原 ID 续启，确证缺失且无未决冲突才预演补建。重复、第三值、查不全或归属不清即停。
global 合问一次可启动 `--provider` 和唯一目标，优先既有 `--workspace`，没有则先手动，建好固定工作区再续开。
明选 `--repo` 或 `--project`（后者可带 `--host`）须核项目、执行目标与多机设置，说明每次新建工作树，无法唯一解析停手动。
bot 仅用 `--bot` 核名称与稳定 ID、新会话及聊天投递，排除全局参数。显式传本机时区，推荐备份 06:00、补采 18:00、巡检 10:00。
第二拍卡逐单必填“实际作用对象”行，列主轮或补采、实际写根或巡检范围、主机与例外、执行身份与运行目标。
列频率时区、摘要前缀、启用后果与停用退路。备份列首轮认领、明文实写与裁剪。逐单回复“批准第几单＋摘要前缀＋仅建禁用或验真后启用”。
仅用 `schedule-apply` 或 `schedule` 经 `_rt06.py` 挂接，禁止手拼 automations create。
先建禁用，再 show 逐字段验真。默认停禁用，只有预演已含且获批 `--enable-after-verify` 才启用并二次 show。
失联或不符按同 ID 核归属，在已批退路内试停复读。仅确证禁用才报已停，否则报未决并阻断后单。

### S8 收尾与日后单点改配
纯初始化即止。原带工作意图仅续只读 patrol、soul check、skills check 或 `backup --dry-run`，实写另批。
入口迁移先走 S2。单改用 `--patch-stdin`，仅合原 config.json，对象递归、数组整体替换，null 是显式值且须过类型校验，无隐式删除，拒未知键。
只读 overrides.json 不回写，列 `overrides_shadowed_keys`，实写前重核两层。边界改变走重绑，换根先执行本包停单与静止检查。
`scope_boundary_changed == false` 仅表示本次改动本身不要求重绑。仅经 S7 list/show 核实已启、模式和完整边界才报现网正常。
未建、禁用、漂移、未核实分别报，仅改留存等业务项不因禁用或查不到定时强迫重绑。
<!-- <<<ORCA_FLEET_MANAGED:FIRST_RUN_MD_END>>> -->

## 运维分节
以下子命令接在 `fleet_ops.py` 后。外置目录需要覆盖时，预演与实写均在子命令后加 `--config-dir <目录> --state-dir <目录>`。
自动感知用 `setup-scan --local-only`。S3 用 `setup-scan --survey-stdin` 读选定范围，默认本机可用 `setup-scan`。
检查 `facts` 中 tools、skills、bundled、plugins、profile_database，另核顶层 migration。看 `gaps`，不能把未采到报成零。
转交 `survey_projection` 前分包过滤。多机先排除未获准的远端，禁止用实际可达名单缩写 hosts.selected。

### 合并必问与默认
问“以下四项都开吗？是否每天只读巡检？”开模块只决定可用能力，不批准修复。
| 开关 | 用户看到的效果 | 边界 |
| --- | --- | --- |
| `modules.skills` | 查全局技能、各工具入口与插件是否一致 | 整理、更新另批，可写 |
| `modules.ai_cli` | 提醒已装命令行工具有新版 | 只读 |
| `modules.safety_baseline` | 查隔离、权限和防误用设置 | 同步另批，可写 |
| `modules.orca_settings` | 查 Orca 安全设置，多机比选定项 | 只读 |
条件题只问散落实体是否配完后另行整理、已装 CLI 是否暂停或关闭检查。检出 `local_venv` 先提示保护。
默认全开，`aiCliStates` 用 active，paused 仅列暂停，disabled 跳过。按包内 assets/defaults 下两份 catalog 取安全基线和白名单。
列 `safetyBaseline`、`orcaSettings`、`hosts.selected` 与 `hosts.exclude` 的实际值。外部命令默认关，localVenv 只在覆盖层声明。
按 assets/defaults/config.example.json 构造完整草稿，保留 schemaVersion、migration 和登记数组，examples 不启用。

### 预演与读回
- 首配完全采纳样例可用 `setup-apply --dry-run`。自选用 `setup-apply --answers-file <完整草稿绝对路径> --dry-run`。
  只读用户提供或明确同意保存的私有输入文件，不把摸底或问答记录写成进度文件。
- 已有配置改一项用 `setup-apply --patch-stdin --dry-run`，例如输入 `{"modules":{"ai_cli":false}}`。只补原主文件已知键。
- 对比 draft_modules、draft_hosts 与生效 modules、hosts，列 changed_fields 和 effective_sha256。被覆盖的改动不报已生效。
- 上述及以下每个预演获批后保留原参数和相同输入，把 `--dry-run` 换成 `--apply --expect-plan-digest <plan_digest>`。每次独立锁定 64 位。
- S6 读回生效模块、主机及外置文件。配置提交不等于完成迁移或启用定时。

### S7 巡检单
全局例 `schedule-apply --provider <代理ID> --workspace <工作区ID> --timezone <时区> --enable-after-verify --dry-run`。
Bot 例 `schedule-apply --bot <名称> --bot-id <稳定ID> --timezone <时区> --enable-after-verify --dry-run`。
默认规则每天 10 点，时区参数省略会用 UTC。调时用 `--rrule "FREQ=DAILY;BYHOUR=11;BYMINUTE=0"`。
预演核 existing_id、binding_id、scope_sha、目标和启用意图。仅挂禁用单则从预演起省略启用开关。
按 S7 逐单审批，实写核 schedule、状态及现网读回。未决按原绑定核对，不删 bindings 绕过冲突。

### 配完后另批两段迁移
仅 skills 开启且有效范围恰为 local。多机配置不自动缩组，另定本机方案。覆盖层遮蔽技能或迁移状态先停。
1. `skills-migrate --stage 1 --dry-run` 列实体和链接。异树同名由用户选权威工具，可加 `--answers-file <路径>` 输入 `{"choices":{"sample":"agents"}}`，也可选 ignored。
   展示复制到 `~/.agents/skills/`、替换各工具入口及备份后果。无效实体、须搬动 .venv 或 Windows 不支持 NTFS 联接就停。
   该段获批实写后核 migration.stage 为 1、实体树与链接，不能重复跑第一段。
2. 可选 `skills-migrate --stage 2 --dry-run` 复核原选择与链接后登记。默认 local_only，可用 `--answers-file <路径>` 提供按名称索引的 registrations。
   独立审来源与锁版信息，另批后核 stage 为 2 和 skills 登记。中断保留第一段，按实际阶段续办。
