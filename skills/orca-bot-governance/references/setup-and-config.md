# 治理配置与来源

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
