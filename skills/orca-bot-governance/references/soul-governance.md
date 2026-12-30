# SOUL 模板与分区治理

## 先查来源与对象
来源注册、重名选择（`templateOverrides`）、`optionalSkills` 和 `examples/` 的边界见[配置向导](setup-and-config.md)「治理分节」。
运行 `soul validate` 校验各来源的 `registry.json`、输出文件和标记。确认 `status` 为 `valid`，在 `templates` 中核对选中的 `source`、版本 `revision`、候选 `candidates` 和分区 `sections`。

按模板声明的区名和顺序解析，不固定区数。至少有两区，区名唯一，且恰有一个 `OVERLAY`。锚点须独占一行，按以下格式成对出现。

| 用途 | 起始行 | 结束行 |
| --- | --- | --- |
| 标明模板身份 | `<!-- OVERLAY:START template=base -->` | `<!-- OVERLAY:END -->` |
| 尚未标明模板的目标 | `<!-- OVERLAY:START -->` | `<!-- OVERLAY:END -->` |
| 普通受管区 | `<!-- BASE:START -->` | `<!-- BASE:END -->` |
| 非 OVERLAY 区自定义豁免（替换实际区名） | `<!-- <区名>:START profile=custom -->` | `<!-- <区名>:END -->` |

只读校验允许模板把 `OVERLAY` 放在任意位置，目标比较仍须符合声明顺序。锚点残缺、嵌套、重名、区序或模板身份不符时停止同步。模板和写入前的目标须为 UTF-8 无 BOM，拒绝混合换行或孤立回车。

对已标模板的目标运行 `soul check --host <环境ID> --bot <BotID> --template <模板ID> --sections all`。确认 `checked`，逐项比较 `targets` 的现值 `before`、预计值 `after`、差异 `changed` 与工具版本 `versions`。
`minCliVersions` 为空时跳过版本检查，否则目标机 CLI 缺失或低于指定的 SemVer 下限就停。

自身 `SOUL.md` 仅可检查。私装时脚本从安装路径所属 Bot 的 `bot.json` 读取 `self_bot_id`，命中时拦截写入和回滚（`SELF_SOUL_FORBIDDEN`）。
全局安装时 `self_bot_id` 为空，`ORCA_BOT_ID` 仅记入 `caller`，不会触发该拦截。调用 Bot 的 Agent 须按[主干执行契约](../SKILL.md)用自身稳定 ID 核对全部 SOUL 写入和回滚目标（含 `rollout` 展开的目标），命中自身或身份不明即停写。

### 全文引用校验与复核
脚本的引用校验（报错前缀 `R04`）扫描整份预期 `SOUL.md`，包括受管区外的正文。对识别出的 `skills/<包名>[/<路径>]`，脚本检查私包是否存在，按文件清单精确匹配包内相对路径。目录引用以 `/` 结尾。
脚本只对本次传入的变更包集合（如联合发布预演中已模拟的包或回滚的私包）比对包名大小写别名。普通 SOUL 检查和同步在不区分大小写的文件系统上可能放过 `TOOL` 与 `tool` 的差异。须另查目标私包目录的实际拼写，逐个核对大小写。

脚本只对识别出的执行引用要求路径指向文件，并在 POSIX 下检查执行位。可识别的形式包括 `exec_files` 中的路径、`exec skills/tool/run.sh` 或 `run skills/tool/run.sh`，以及行首、紧跟反引号或紧跟 `$ ` 的 `./`，例如行内代码 `` `./skills/tool/run.sh` ``。
`run ./skills/tool/run.sh`、列表项 `- ./skills/tool/run.sh`、缩进行或补填正文中的 `./` 可能只按普通文件检查。对未确认被识别的执行引用，须另核实际文件和 POSIX 执行位，不能仅凭 `checked` 或 `verified` 放行。有缺口就停。缺私包或执行位时转[私包与救援](private-skills.md)「先查再选」补齐并复验，再回来重新预演。

## 按意图选一个写入口

### 同步已有分区
运行 `soul sync --host <环境ID> --bot <BotID> --template <模板ID> --sections all --dry-run`。默认 `all` 排除 `OVERLAY`，也可用 `--sections <区名1,区名2>` 缩小范围。默认跳过 `profile=custom`，明确要求覆盖时才加 `--include-custom` 重新预演。
每个待同步区都必须位于 `OVERLAY` 之后。核对区外正文、`OVERLAY` 和所有未选区逐字节不变。

### 接管整份文档
运行 `soul adopt --host <环境ID> --bot <BotID> --template base --dry-run`。接管和下方补标都须显式指定单个目标，不能用 `all`。接管要求模板首区为 `OVERLAY`。
展示整份替换会丢失的个性化内容。已有模板标签时须另获覆盖许可，才可加 `--allow-overwrite-managed` 重演。裸标记先核身份，不强行接管。

`soul adopt` 整份原样复制所选模板内容，沿用已有目标的换行符，不自动替换占位符。若 `templateOverrides` 选中同名自定义源或使用其他模板，按 `soul validate` 的 `output`、`sections` 核对来源，并从预演 `plan_file` 中的模板正文确认实际锚点与待填项。后续命令沿用实际模板 ID。

以下路径、4 行锚点和占位符清单仅适用于已核实的官方一期 `base`。`soul adopt --template base` 此时复制 `templates/base/SOUL.md`，共含 8 种、9 处 `{{占位符}}`。

- `OVERLAY` 前的导语含两处 `{{BOT_NAME}}`，以及各一处 `{{BOT_ROLE}}`、`{{BOT_POSITIONING}}`。
- `OVERLAY` 内须填 `{{RESPONSIBILITIES}}`、`{{OUT_OF_SCOPE}}`、`{{WORKSPACE_AND_SOURCES}}`、`{{EXTRA_REDLINES_AND_GATES}}` 和 `{{COLLABORATION_PREFERENCES}}`。
- `BASE` 没有占位符。

按下方契约接管并确认 `verified` 后，依据目标职责补齐导语和 `OVERLAY`。补填是独立编辑，先列出替换清单并确认授权，保留全部锚点、受管区字节、UTF-8 无 BOM 和原换行符。官方一期须保留 4 行锚点和整个 `BASE`。逐处读回并按上文复核新增引用，不能用 `soul check` 代替占位符核对。
补填会改变整份文件摘要。若相对原事务出现第三值 Z，即目标已被改成既非变更前原态 X、也非计划预期态 Y 的状态，保留现场，禁止覆盖或强退。

### 只补模板标签
运行 `soul tag --host <环境ID> --bot <BotID> --template base --dry-run`，只为裸 `OVERLAY` 起始行补标。更改已有标签须加 `--retag` 重新预演。核对其余字节不变。

## 执行与读回
按[主干执行契约](../SKILL.md)审批和执行，例如 `soul sync --apply --plan-file <p>`。核实 `verified`、逐项 `decision` 与实际变更的 `tx_id`。
写后按同范围复跑 `soul check`。接管并补填后确认受管区（官方一期为 `BASE`）一致，核对后续同步会逐字节保护导语和 `OVERLAY`。若只补标，报告剩余分区差异，不自动同步。
完成后回主干汇报，孵化中则回[首份受管 SOUL](incubate-bot.md)交账。若 `stopped` 或需要回滚，列明已完成和未决项，按原 `tx_id` 转[救援优先](private-skills.md)。
