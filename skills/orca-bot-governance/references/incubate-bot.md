# 从创建提议到首份受管 SOUL

## 创建边界
仅在 Bot 对话中且维护者明确要求时发起孵化。先查现有 Bot 能否覆盖职责，避免重复创建。核实目的、归属机与工作区接管后果，提议内容获明确批准后才发卡。普通终端没有提议界面时停在清单。

按[配置向导](setup-and-config.md) S3 剥离环境路由变量，固定已核验的 Orca 构建。在原对话运行时显式选择归属。
- 本机用 `orca bot create --offer --name <名称> --purpose <一句职责> --environment local --json`。
- 异机先确认支持，再用 `--on <已保存服务器>` 指定归属，不夹带工作树。

`orca bot create --offer` 只发卡。用户拒绝或尚未接受时没有新 Bot，不落文件。创建批准不授权后续治理。
接受后运行 `orca bot list --environment <目标环境ID> --json`，只保留目标运行时的本地注册行，筛选必要字段转成列表，不回显原始正文。
与维护者核对新 Bot 的稳定 ID、归属、`bot.json` 和初始 `SOUL.md`。重名、目标未纳管或命中自身时先停。

## 先备齐依赖
按[配置向导](setup-and-config.md)「治理分节」确认来源，按[SOUL 治理](soul-governance.md)运行 `soul validate`。根据实际引用和拟填写的职责确认是否需要私包。无依赖时记录结论，缺少已登记来源时转配置向导 S8 改配，读回后再继续。
有依赖时逐包运行 `skills sync --host <环境ID> --bot <新ID> --skill <包名> --dry-run`，列明同名冲突、执行位和回退限制。
按[主干执行契约](../SKILL.md)独立审批并实写，核对 `completed` 和同名全局包未改，再用 `skills check --host <环境ID> --bot <新ID>` 复验。
按[SOUL 治理](soul-governance.md)「全文引用校验与复核」检查模板及拟补填内容，另核包名实际大小写、脚本未确认识别的执行文件及 POSIX 执行位。缺依赖、试装失败、全文引用校验（`R04`）或人工复核未通过时停在接管前，转[私包与救援](private-skills.md)处理，不写悬空引用。

## 首份受管 SOUL
目标已经受管时转[SOUL 治理](soul-governance.md)，不强制覆盖。否则运行 `soul adopt --host <环境ID> --bot <新ID> --template base --dry-run`，对照初始职责说明整份替换的影响及个性化内容如何保留。
`soul adopt` 只整份复制模板内容，不自动替换占位符。若 `templateOverrides` 选中自定义源或使用其他模板，以 `soul validate` 的 `output`、`sections` 及预演计划中的实际模板正文确定待填项，预演和复查均用所选模板 ID。
另批接管计划后执行 `soul adopt --apply --plan-file <p>`，核对 `verified`、实际提交和 `tx_id`。
按 SOUL 治理「接管整份文档」确认补填授权，按所选模板补齐实际待填项并保留锚点和受管区。对于已核实的官方一期 `base`，填完导语与 `OVERLAY` 中 8 种、9 处 `{{占位符}}`，保留 4 行锚点与 `BASE` 字节不变。
逐处读回补填内容，复核新增引用的包名拼写、实际文件与 POSIX 执行位，再运行 `soul check --host <环境ID> --bot <新ID> --template base` 复验。有缺口即停，不能仅凭 `checked` 或 `verified` 放行。
回主干分别报告创建结果、已装私包、是否接管、占位符是否填完和未决缺口。失败时保留已完成项与首备，不删除 Bot 或自动卸包。需要回滚时按原 `tx_id` 转[救援优先](private-skills.md)。
