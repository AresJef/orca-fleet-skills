# Orca Fleet Skills

为 Orca 单机和多机环境提供巡检、Bot 治理、备份与恢复。三个 Skill 可以单独安装，也能共用一次主机发现。先选要完成的任务，再点名对应的包。

| 我想做什么 | 入口 | 操作边界 |
| --- | --- | --- |
| 巡检全局技能与插件，核对 AI CLI 版本、安全基线和 Orca 设置 | [orca-fleet-ops](skills/orca-fleet-ops/SKILL.md) | 支持受控迁移、更新和回滚。只提醒 CLI 升级，不改 Orca 设置数据库 |
| 同步 Bot 的 SOUL、私有技能，孵化 Bot 或处理未结事务 | [orca-bot-governance](skills/orca-bot-governance/SKILL.md) | 仅手动治理，不挂定时，不维护全局技能 |
| 备份 Bot、补采离线主机、处理告警或独立恢复 | [orca-bot-backup](skills/orca-bot-backup/SKILL.md) | 只采集 `SOUL.md`、`MEMORY.md`、`memory`、`skills`、`config`，不做整机镜像 |

## 安装与第一次使用

准备可运行的 Python 3.9+ 和已连接目标环境的 Orca CLI。脚本只用 Python 标准库。每个 `skills/<包名>/` 去掉 `tests/` 后就是完整的独立分发单位，保留原目录名和内部结构。将所需目录复制到宿主注册的技能目录，整套安装就并排复制三个目录。全局安装可放在 `~/.agents/skills/`，Bot 私装放在对应 Bot 的 `skills/` 下。无需另装仓根 shared 或 tools。

**单机**可以直接说「使用 $orca-fleet-ops，只巡检本机。缺配置时先展示配置计划。」向导先检查安装身份和已有配置。可信发现且只选本机时跳过远端问题。

**多机**可以说「使用 $orca-bot-backup，列出本机和可选远端，选定后预演备份，暂不开定时。」核对主机清单、遗漏项、备份根和写者。备份会产生明文副本，请选择受保护的目录。多包联用时通过内存传递脱敏主机信息。详见[首次使用流程](shared/first-run.md)。

在仓根可用以下命令检查全局模式。已安装时请改用实际安装目录下的脚本和已验证的 Python 绝对路径。

```sh
python -I -B skills/orca-fleet-ops/scripts/fleet_ops.py setup-scan --local-only
python -I -B skills/orca-bot-governance/scripts/gov.py setup scan --local-only
python -I -B skills/orca-bot-backup/scripts/bot_backup.py discover --local-only
```

`absent` 进入首配，`ready` 继续原任务，`blocked` 停写核账。备份的 `discover --local-only` 在 `blocked` 时退出 1，仍会输出有效 JSON。请读取 `config_state` 和 `blocked_reason`，避免误判为脚本崩溃。

人工写入口默认预演，可显式传 `--dry-run`。点名和回答问题均不授权写入。核对目标、差异和退路后逐项批准，运维用 `--apply --expect-plan-digest`，备份和恢复用 `--apply --expect-plan-sha`，均传完整 64 位十六进制摘要。治理使用已核验摘要的原计划文件和 `--apply --plan-file`。计划漂移须重新预演。

保存配置与创建定时分开审批。新定时先禁用，只有另批 `--enable-after-verify` 才验真后启用。换根前逐单停用并复读，确认旧根无在途写者和未结提交。不要用 `precheck` 试跑，它可以触发真实备份。

## 配置与状态放在哪里

下表各路径后追加包名。配置目录存放 `config.json` 和只读覆盖层 `overrides.json`。升级技能时保留外置配置和状态。

| 安装方式 | 配置目录 | 状态目录 |
| --- | --- | --- |
| macOS / Linux 全局 | `$XDG_CONFIG_HOME`，默认 `~/.config` | `$XDG_STATE_HOME`，默认 `~/.local/state` |
| Windows 全局 | `%APPDATA%` | `%LOCALAPPDATA%` |
| Bot 私装 | Bot 下的 `config/` | Bot 下的 `state/` |

更换配置或状态目录前先核对旧目录的事务、写者与定时。新目录显示缺配无法证明旧任务已停。

## 紧急救援

- 仅剩归档时，可将可信的 [restore_bot.py](skills/orca-bot-backup/scripts/restore_bot.py) 单独复制到空目录，运行 `python -I -B restore_bot.py --source ARCHIVE --target TARGET --dry-run`。替换为归档和目标绝对路径，核对身份、冲突与恢复摘要后再批准。详见[独立恢复](skills/orca-bot-backup/references/restore-and-rollback.md)。
- 治理配置损坏时可直接运行 `python -I -B skills/orca-bot-governance/scripts/gov.py rollback --tx-id TX` 预演，替换 TX 为原事务 ID。获批后用同一入口的 `rollback --apply --plan-file PLAN`。复核终态后才另行预演 `cleanup-backups --tx-id TX`。遇到未结意图先按清单核对现场，切勿直接删锁。

## 开发验证

修改共享源后运行 `python -I -B tools/sync_shared.py --sync` 更新受管副本。首次配置说明按核心段和定时段同步，三个包都包含核心段，只有运维和备份包含定时正文。验证已有检出时直接检查漂移。

```sh
python -I -B tools/sync_shared.py --check --json
python -I -B -m unittest discover -s tests -v
python -I -B -m unittest discover -s skills/orca-fleet-ops/tests -v
python -I -B -m unittest discover -s skills/orca-bot-governance/tests -v
python -I -B -m unittest discover -s skills/orca-bot-backup/tests -v
```

各测试命令追加 `-t .` 可从仓根发现。[CI](.github/workflows/ci.yml) 在 macOS、Ubuntu 和 Windows 上分别使用 Python 3.9 与 3.12，共六格，检查同步、严格文档审计、两种测试发现方式和工作树洁净度。

采用 [MIT License](LICENSE)。
