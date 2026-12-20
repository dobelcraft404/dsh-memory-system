# 运维手册（OPERATIONS）

## 1. 日常健康检查（只读）

```powershell
cd <仓库目录>
python -X utf8 tools\govern_memory.py audit
Get-ScheduledTask -TaskName 'DSH-Memory-*' | Select-Object TaskName,State,@{n='Last';e={$_.LastRunTime}},@{n='Next';e={$_.NextRunTime}},@{n='Result';e={$_.LastTaskResult}} | Format-Table -AutoSize
Get-Content state\last_run.json -TotalCount 3        # 查看 last_success_at（文件较大，别整份打印 processed）
Get-Content state\emotion-state.md -TotalCount 6     # 仅确认状态文件在更新
Get-ChildItem logs\task-consolidate-*,logs\task-produce-* | Sort-Object LastWriteTime -Descending | Select-Object -First 5 Name,Length,LastWriteTime
```

`audit` 检查：各层索引/文件数、long 索引条目的 frontmatter status、长期条目置信度分布、活跃但未入索引的孤儿、残留候选与字节数、治理备份占用。写操作前先预览，确认输出中只有预期对象再加 `--apply`。

## 2. 任务与日志

| 现象 | 先查 | 处置 |
|---|---|---|
| 短期记忆不增长 | `state/producer_state.json` 的 `last_run_at/runs/failures/quarantine/pending`；`logs/producer.log`；`logs/task-produce-*.log` | `failures` 看原因；`quarantine` 为会话连续失败 3 次，可等会话更新或 `produce_short_term.py --retry-quarantined --verbose`；`pending` 非空说明有未写完的已抽取结果，下轮会先续写 |
| 整理没跑 | `state/last_run.json` 的 `last_success_at`；`logs/consolidate.log`、`logs/task-consolidate-daily-*.log` | 6 小时幂等窗口内 SessionFlush 可能被跳过，属设计；要立即重跑用 `python -X utf8 run-consolidate.ps1` 等价的 `windows\run-consolidate.ps1 -Reason manual` 或 `consolidate_memory.py --force`；锁被占时任务安静退出 0，不重试 |
| 退出码 127/4 | Python 健康检查失败 / 找不到 node | run-*.ps1 会探测 Python313→312→314→311；确认 `python -c "import encodings,json,logging,re;print('ok')"`；read_session.js 需要 Node 22+ |
| 治理/合并不动 | 是否被 `.consolidate.lock` 占用 | 等整理结束再试；治理工具不会抢占 |
| kb_sync 失败 | `kb_sync.py --check`；`backups/kb_sync/`；Obsidian 插件状态 `state/kb_auto_sync_status.json` | 用最近一份备份手工还原受影响文件；兜底任务当前未注册，可手动 `python -X utf8 tools\kb_sync.py --root <仓库目录> --apply` |

日志不自动轮转。旧日志可人工归档，但至少保留最近一轮用于排障；不要删除 `logs/launcher.log` 里排查失败任务所需的近期记录。

## 3. 备份与恢复

- **每日备份**：`windows\backup-memory.ps1` 用 robocopy 把本仓库同步到 `<backup-root>\memory-system`，把 `~/.dsh/profiles`、`~/.dsh/AGENTS.md` 备份到 `<backup-root>\dsh\`。排除 `.locks`、`__pycache__`、`tests\tmp-consolidate`、`state\llm.json`（密钥备份需单独安全保管）。不 `/MIR`，所以源端删除或隔离不会清除目标端旧副本；目标端旧备份中仍可能留有已隔离的历史残留，需要另行清理。
- **治理备份**：每次 `rebalance --apply`、`quarantine --apply` 都会先写 `backups\governance\<时间戳>-<kind>/manifest.json`；rebalance 同目录 `files/` 保存被改条目和两份索引的原字节。quarantine 的移动清单记录每项隔离路径。
- **合并备份**：`backups\merge\<stamp>\files\` 保存成员条目与 long-term 索引原件，`manifest.json` 记录新 id 与成员。
- **恢复步骤**：
  1. 确认没有整理任务在运行（或等锁释放）；
  2. 预览：`python -X utf8 tools\govern_memory.py restore --backup-dir "<备份目录>"`；
  3. 执行：同命令加 `--apply`；rebalance 会原位恢复条目与索引，quarantine 会把文件从隔离区拷回原相对路径（隔离副本保留）；
  4. 跑 `govern_memory.py audit` 与 `python -X utf8 tests\smoke_mcp.py` 验证。merge 备份是普通文件快照，可按 manifest 的 `backup_files` 手动拷回。
- **回滚范围**：治理 restore 只处理其 manifest 记录；不会撤销后续其它写者的修改（恢复会覆盖这些文件，需自行评估时间窗口）。

## 4. 容量治理操作

```powershell
python -X utf8 tools\govern_memory.py rebalance --max-long-term 800             # 预览选中哪些条目
python -X utf8 tools\govern_memory.py rebalance --max-long-term 800 --apply     # 先备份后执行
python -X utf8 tools\govern_memory.py quarantine --apply                        # 隔离清单固定，只移残留
python -X utf8 tools\govern_memory.py audit                                     # 事后核对
```

- 选择顺序：`(索引 confidence 升序, updated_at 升序, id)`，超额部分降级；不删文件、不改置信度、不改正文。mid 索引行指向原 `long-term/entries/<id>.md`。
- 若将来要重新把降级条目升级回长期，不应直接改索引，需评估与整理器衰减/晋升逻辑的交互；当前没有自动容量再平衡任务，需要手动执行。
- 合并：先 `merge_memories.py --report` 预览。默认阈值 0.90 且只用文本相似度，宁可不合并也不误并；真正重复的候选必须人工读正文确认主题是否同一事实。`--apply` 后所有成员（含最新一条）都标 merged，新 id 为唯一 active 代表并入索引。
- 残留候选清单在 `govern_memory.py` 的 `RESIDUE_EXACT`/`RESIDUE_GLOBS` 中硬编码；新增清理对象前先审阅是否真实活跃，避免把锁、state、日记放进去。

## 5. 安全清单

- 密钥只在 `state\llm.json`（以及 DSH 凭证目录），不写入文档、日志、测试或回归样例；不要用真实密钥跑测试，隔离区与旧备份若可能含密钥副本，仍需限制访问并单独清理。
- 递归删除只用 `tools\safe-remove.ps1 -Path <目标> -AllowRoot <根>`，默认预览；本仓库治理工具不删除记忆条目。PowerShell 脚本不要用 `$home/$profile/$PSHOME/$env:*` 充当路径变量。
- 主模型只读 `long-term/ mid-term/ short-term/ diary/`、`persona.md`、`emotion-state.md`、`SUGGESTIONS.md`；写入只走后台脚本/MCP/显式运维命令。
- `diary.py export` 明文落盘；`diary_read` 返回的是用户私密内容，只用于回应用户，不进入文档或归档。
- MCP 读取类诊断（`search_memory`、`get_memory_index`、`archive_search`）可用于真实 root；会写盘的 `read_memory_entry/session_search/archive_write/diary_write` 不要用于不期望副作用的环境。

## 6. 修改后的验证清单

```powershell
python -X utf8 -m py_compile memory_system.py consolidate_memory.py produce_short_term.py memory_names.py tools\retrieval.py tools\kb_sync.py tools\govern_memory.py tools\merge_memories.py
python -X utf8 -m unittest tests.test_memory_search tests.test_kb_sync tests.test_archive_write_rollback tests.test_diary_mcp tests.test_govern_memory tests.test_merge_memories
python -X utf8 tests\smoke_mcp.py
python -X utf8 tools\govern_memory.py audit
```

预期：全部单元/冒烟通过、audit 中 long/mid 索引 id 互不重复、long 层文件状态无异常、残留为 0。若后台计划任务在修改验证期间启动，以日志时间核对是否有并发写入。
