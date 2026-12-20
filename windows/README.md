# Windows 任务计划（systemd timer 的等价物）

本机 Windows 11 没有可用的 systemd 用户实例（WSL 的 `systemctl --user` 返回 `offline`），所以用任务计划实现同样的触发。前四个由 `register-tasks.ps1` 注册，第五个归档同步任务由 `register-kb-sync-task.ps1` 单独注册：

| 任务 | 触发 | 对应 systemd timer / 说明 |
| --- | --- | --- |
| `DSH-Memory-Consolidate` | 每天 03:00；`StartWhenAvailable` 错过补跑；随机延迟 0~30 分钟 | `memory-consolidate.timer`；脚本内 6 小时幂等 |
| `DSH-Memory-SessionFlush` | 登录 5 分钟后；之后每小时检查 | `memory-session-flush.timer`；同样受 6 小时幂等约束 |
| `DSH-Memory-Produce` | 每 3 小时 | 新增任务：读取 DSH 会话 → flash 提炼 → `short-term/`；按会话 `max_seq` 去重，**没有新消息时一个模型请求都不发** |
| `DSH-Memory-Backup` | 每天 03:40；随机延迟 0~10 分钟 | 新增任务：`robocopy /E /XO` 增量备份到 `F:\dsh-memory-backup`，从不删除目标文件 |
| `DSH-Memory-KbSync`（可选兜底，**未注册**） | 每 30 分钟（`Once` 起算，重复 3650 天；`StartWhenAvailable`） | 日常自动同步已改由 Obsidian 本地插件 `KB Auto Sync` 按保存事件触发；此计划任务只在不想用插件时手动注册，二者不要同时启用 |

## 注册

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File D:\dsh-memory-system\windows\register-tasks.ps1
# 归档同步任务（单独注册，可重复运行 -Force 覆盖）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File D:\dsh-memory-system\windows\register-kb-sync-task.ps1 -Root D:\dsh-memory-system
```

可选参数：

```powershell
# 数据目录换到 F 盘
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\register-tasks.ps1 -Root 'F:\dsh-memory-system'

# 指定 Python
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\register-tasks.ps1 -Python 'C:\Python311\python.exe'

# 换备份目标
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\register-tasks.ps1 -BackupDestination 'E:\dsh-memory-backup'
```

不需要管理员权限，不需要密码。任务以当前用户身份运行，默认“只在用户登录时运行”；笔记本合盖/注销后不会跑，登录后由 `StartWhenAvailable` 补跑。

## 短期记忆生产者

`produce_short_term.py` 是唯一会主动读会话记录的组件：

1. 用 `tools/read_session.js` 解压 `~/.dsh/sessions/**/session.v4.jsonl.zstd`
   （DSH 写的是**多帧** zstd，Node 22+ 的 `zlib.zstdDecompressSync` 只解第一帧，
   所以按 magic 切帧逐段解压）；
2. 只取用户/助手的 `text` 块，跳过 reasoning、工具调用与结果；
3. 调用 `state/llm.json` 里配置的 `deepseek-flash`，**一次调用**同时产出：
   - 0~6 条原子命题 → 写入 `short-term/<日期>_<时间>_<会话>_<序号>.md`，frontmatter 与
     `consolidate_memory.py` 的解析器对齐（`id/title/created_at/updated_at/source/tags/importance`）；
   - 情绪事件（若有）→ `emotion-state.md`，强度封顶 0.9，衰减仍由 `consolidate_memory.py` 负责；
   - 关系档案重写 → `persona.md`（整体重写、不追加，≤1600 字，推断内容标 `[推测]`）；
   - 接续句 → `state/last_session.json`（下次会话由 `read_emotion_state` 一并返回）。
4. 情绪/档案/接续句复用同一次模型调用，**不额外发请求**；送模型前会先抹掉疑似 Key/Token。

手动测试：

```powershell
$py = "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe"
& $py -X utf8 D:\dsh-memory-system\produce_short_term.py --root D:\dsh-memory-system --dry-run --verbose
& $py -X utf8 D:\dsh-memory-system\produce_short_term.py --root D:\dsh-memory-system --limit 1 --verbose
```

`state/llm.json` 含 API Key，已用 `icacls` 去掉继承、只授予当前用户读写；该文件
**不会**进入 F 盘备份（`backup-memory.ps1` 里 `/XF llm.json`）。

## 增量备份

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File D:\dsh-memory-system\windows\backup-memory.ps1
```

- 目标：`F:\dsh-memory-backup\memory-system` 与 `F:\dsh-memory-backup\dsh`（profiles + AGENTS.md）；
- 只增量（`/XO`），**从不**用 `/MIR`，源端误删也不会连带删除备份；
- 排除 `.locks`、`__pycache__`、`tests\tmp-consolidate` 和 `llm.json`；
- 日志：`logs/backup.log`；robocopy 退出码 0~7 视为成功。

## 记忆衰减（代谢）

`consolidate_memory.py` 每次运行会顺带做一次纯代码衰减，零 Token：

- 周期 30 天，每周期置信度 × 0.8；
- “最近使用时间”取 `updated_at` 与 `state/memory_access.json` 的较晚者；`read_memory_entry` 每次真实读取都会登记，常被用的条目老得慢；
- 长期置信度 < 0.35 → 降级到中期索引（文件不动，frontmatter 的 `type`/`status` 改为 `mid-term`）；
- 中期置信度 < 0.20 → 退出索引，`status: archived`，文件保留可找回；
- 测试：`tests/build_decay_fixture.py` 造夹具，`tests/check_decay_access.py` 验证访问登记。

## 验证

```powershell
Get-ScheduledTask -TaskName 'DSH-Memory-*' | Format-Table TaskName, State
Get-ScheduledTaskInfo -TaskName 'DSH-Memory-Produce'
Start-ScheduledTask -TaskName 'DSH-Memory-Produce'
# 2026-12-17 起每次运行写独立日志（不再共用 task-stdout.log，避免并发占用导致 exit 1）：
Get-ChildItem D:\dsh-memory-system\logs\task-consolidate-*.log | Sort-Object LastWriteTime | Select-Object -Last 2 | Get-Content -Tail 30
Get-ChildItem D:\dsh-memory-system\logs\task-produce-*.log | Sort-Object LastWriteTime | Select-Object -Last 2 | Get-Content -Tail 30
Get-ChildItem D:\dsh-memory-system\logs\task-kb-sync-*.log -ErrorAction SilentlyContinue | Sort-Object LastWriteTime | Select-Object -Last 2 | Get-Content -Tail 30
Get-Content D:\dsh-memory-system\logs\launcher.log -Tail 20
Get-Content D:\dsh-memory-system\logs\consolidate.log -Tail 50
Get-Content D:\dsh-memory-system\logs\producer.log -Tail 50
Get-Content D:\dsh-memory-system\logs\backup.log -Tail 30
# 验证自我状态（情绪 + 关系档案 + 接续句）与 6 个工具
& "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe" -X utf8 D:\dsh-memory-system\tests\check_self_state.py D:\dsh-memory-system
# 验证记忆衰减：造夹具 → 干跑看计划 → 实跑 → 再跑一次应为 0 变化
& "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe" -X utf8 D:\dsh-memory-system\tests\build_decay_fixture.py D:\dsh-memory-system\tests\tmp-decay
& "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe" -X utf8 D:\dsh-memory-system\consolidate_memory.py --root D:\dsh-memory-system\tests\tmp-decay --force --dry-run --no-llm --verbose
```

## 删除

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File D:\dsh-memory-system\windows\unregister-tasks.ps1
```

只删任务，不动数据。

## 与 6 小时幂等的关系

Consolidate 与 SessionFlush 可能在同一时间段触发（例如 03:00 每日任务和每小时补跑撞车）。`consolidate_memory.py` 开头会检查 `state/last_run.json`：距上次成功不足 6 小时就直接退出，因此不会重复调用模型、不会重复写记忆。

Produce 不复用这个 6 小时闸门，而是按“每个会话的 `max_seq` + 已写入命题哈希”去重：没有新消息的会话在解压后比对 `seq` 就跳过，**不会发起任何模型请求**；日志最后一行会打印“模型调用 N 次”，空跑时 N=0，可直接当作用电量证明。3 小时的节奏是为了避免把同一段对话切成多批、产出大量近义条目。

## 归档同步（kb_sync）与日志并发修复

- **知识库融合**：Obsidian vault 根 = `D:\dsh-memory-system`；`archive/` 可编辑，其它生成层在 `.obsidian/app.json` 中被忽略。新建笔记默认落 `archive/inbox/`。自动同步由 `.obsidian/plugins/kb-auto-sync` 本地插件完成：监听 `archive/` 新建/修正/重命名/删除，停 2 秒后调用 `windows/run-kb-sync.ps1` → `tools/kb_sync.py --apply --quiet`（增量，无变化不写）；Obsidian 启动时补同步，命令面板可手动「立即同步归档索引」，状态在 `state/kb_auto_sync_status.json`。也可随时手动 `python -X utf8 tools\kb_sync.py --apply`。
- **只写必要字段**：`tools/kb_sync.py` 保留正文和未知 Properties，只规范化 `id/title/domain/subdomain/tags/summary/created_at/status`；支持 Obsidian 的 YAML 块列表 tags。同步前先干跑，`--check` 可做巡检（0 一致 / 1 漂移 / 2 错误）。
- **日志并发修复（2026-12-17）**：`run-consolidate.ps1` 与 `run-produce.ps1` 原先都以 `Out-File -Append` 写同一个 `logs\task-stdout.log`，同一时刻触发时会因文件被占用抛异常并 exit 1（历史 launcher.log 中数十次 FATAL）。现每次运行写独立文件：`task-consolidate-<reason>-<时间>-<pid>.log`、`task-produce-<时间>-<pid>.log`、`task-kb-sync-<时间>-<pid>.log`（kb_sync 成功且无输出时不建日志）。旧 `task-stdout.log` 保留为历史，不再追加。2026-12-17 用桩脚本并发实测 consolidate/produce 同时触发均 exit 0 且日志独立。
- **PowerShell 编码注意**：两个旧脚本含中文，必须保持 UTF-8 **带 BOM**（Windows PowerShell 5.1 对无 BOM 文件按 ANSI 解析会报字符串未终止）；`run-kb-sync.ps1`、`register-kb-sync-task.ps1` 为纯 ASCII，无此问题。
- **回滚**：kb_sync 的每次 `--apply` 改动都在 `backups/kb_sync/<时间戳>/` 留有旧 INDEX、旧 manifest、被改笔记原文（可用普通复制手工恢复；恢复后重跑 apply 会重新对齐）。自动同步回滚：在 Obsidian 设置 → 第三方插件关闭 KB Auto Sync，或从 `.obsidian/community-plugins.json` 移除 `kb-auto-sync`，重启 Obsidian；彻底移除可删除 `.obsidian/plugins/kb-auto-sync/`。若曾注册兜底任务：`Unregister-ScheduledTask -TaskName 'DSH-Memory-KbSync' -Confirm:$false`（只删任务不动数据）。

## 已知限制

- 任务计划不会在系统休眠时唤醒机器；`StartWhenAvailable` 只保证“下次有机会时补跑”。
- 如果公司策略禁止用户级任务计划，需要改用管理员注册或 Windows 服务；本脚本不自动提权。
- 新任务日志每次运行独立文件、不自动轮转（consolidate/produce 每次运行都会有日志）；长期运行请按时间清理 `logs\task-*.log`，或后续加轮转脚本。`task-kb-sync-*.log` 仅在失败或有输出时生成。
- 备份只覆盖记忆系统与 profile 配置，不包含 `~/.dsh/sessions`（体积大且含隐私）。
