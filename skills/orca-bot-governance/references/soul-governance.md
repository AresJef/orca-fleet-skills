# SOUL 模板与分区治理

## 先查来源与对象
下列接 `gov.py`。`soul validate` 校验来源 registry.json、输出文件与标记，核 valid、templates 中的 source、revision、candidates 和 sections。
公开 base 是两区实例。按各模板声明的 N 区解析，至少两区，名称唯一且恰有一个 OVERLAY。examples 不入选，optionalSkills 只提示。
重名须在 templateOverrides 下按模板 ID 指定完整 from 集合与其中一个 use，来源增减重核，不能按注册顺序抢占。
`soul check --host <环境ID> --bot <BotID> --template <模板ID> --sections all` 只读比较目标。省略选择器可能覆盖全部配置主机与 Bot。
核 checked、targets 中的 before、after、changed 和 versions。命中自身仅可检查，脚本按 self_bot_id 物理拦截自身 SOUL 写入和回滚。
可选 minCliVersions 为空则跳过，配置后按目标机 CLI 版本与 SemVer 下限核对，缺失或低于要求先停。

## 按意图选一个写入口
- `soul sync --host <环境ID> --bot <BotID> --template <模板ID> --sections all --dry-run` 同步已有受管文档。
  all 排除 OVERLAY，也可用 `--sections <区名1,区名2>`。默认跳过 profile=custom，明确要求覆盖才加 `--include-custom` 重演。
  只读允许 OVERLAY 位于任意区序，写同步要求每个待同步区都在它之后。核未选区、区外正文和 OVERLAY 字节不变。
- `soul adopt --host <环境ID> --bot <BotID> --template base --dry-run` 整份接管，要求 OVERLAY 在首位。
  先展示原有个性化内容损失。已标模板的受管文档需另批 `--allow-overwrite-managed` 再预演，裸标记先核身份，不强接。
- `soul tag --host <环境ID> --bot <BotID> --template base --dry-run` 仅给未标模板的 OVERLAY 起始行补标。
  改已有标签须 `--retag`，核其余字节不变。tag 与 adopt 都要求显式单个目标，不能用 all。
标记缺对、嵌套、重名、区序不符、模板身份不符即停。写前拒绝 BOM 或混合换行。按 R04 检查整份结果引用，缺私包先补齐。

## 读回
显示目标、差异、受保护字节、首备与完整 plan_sha256 对应前缀。获批后保留同一子命令与外置路径，仅加 `--apply --plan-file <p>`。
例如 `soul sync --apply --plan-file <p>`。不重传目标参数。核 verified、逐项 decision 与 tx_id，再按同范围 check。
stopped 列已完成和未决，第三值保现场。需退回时按原事务切换救援阶段。
