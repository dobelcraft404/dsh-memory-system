# DSH 本地记忆与归档系统

> 给 [DeepSeek Harness](https://github.com/deepseek-ai) 配套的本地**记忆 / 归档 / 加密日记 / 情绪与关系状态**方案。数据全部保存在本机，不依赖数据库或在线记忆服务；后台整理可由 Windows 计划任务或 systemd timer 定时执行。
>
> 仓库中的代码与文档主要由 AI 生成，人类负责需求设定与验收。

## 它解决什么问题

长期对话的 Agent 有两个硬伤：**上下文有上限**，**明天的它不记得今天的你**。本系统把「记得」拆成可治理的几层：

| 层 | 位置 | 作用 | 主要写入者 |
| --- | --- | --- | --- |
| 短期记忆 | `short-term/` | 会话结束后抽取候选摘要、情绪与接续信息 | `produce_short_term.py` |
| 长期 / 中期记忆 | `long-term/`、`mid-term/` | 可检索的结论，带置信度、衰减与容量降级 | `consolidate_memory.py`、`tools/govern_memory.py` |
| 归档知识库 | `archive/` | 长笔记、方案、复盘；总索引 + 年-月摘要索引 | MCP `archive_write`、Obsidian / `tools/kb_sync.py` |
| 加密日记 | `diary/` | Windows DPAPI 按当前用户加密的私密记录 | MCP `diary_write` / `tools/diary.py` |

情绪状态与关系档案（`emotion-state.md`、`persona.md`）由生产者更新、整理器衰减；它们不是随机生成的装饰数据。

## 主要更新（2026-12）

- **统一主动检索 `search_memory`**：一次在 `long-term`、`mid-term`、`archive` 三层检索，BM25F 风格字段打分 + 查询覆盖率 + 短语加成 + 别名 + 跨层归一。默认 `detail=brief, limit=5` 只返回精简候选，降低上下文占用；支持 `scope`、精确 `tag`、`detail=full`，按需再读全文。
- **证据门槛与弱提示**：`cross_score < 0.10` 的绝对噪声丢弃，低于本轮最高分 `0.5` 倍的弱尾项裁掉；过滤后最高分 `< 0.30` 时附 `weak_note`，提醒把低分结果当线索而不是事实。
- **检索缓存**：模块、已校验路径与正文签名缓存；正文 `(mtime_ns, size)` 变化即失效，归档越界路径不读取。
- **命名 v2**：条目文件统一为 `<可读摘要>-<稳定后缀>.md`，日期不再占据人类可读文件名；`id` 仍是主键，`date: YYYY-MM-DD` 写入 frontmatter。归档月目录不变，文件名主体清理非法字符并限制长度。
- **「摘要的摘要」月索引**：每个 `archive/<domain>/<subdomain>/YYYY-MM/` 自动生成 `INDEX.md`（速览 + 双链记忆清单）；`archive_write` 写后即时刷新，`kb_sync --apply` 全量收敛，`--check` 检测漂移。
- **容量治理**：长期索引默认上限 **800** 行，超额按「置信度低优先、较久未更新优先」降级到 `mid-term`（`demotion_reason: capacity`），不删除文件、不改置信度。新增 `tools/govern_memory.py` 的 `audit` / `rebalance` / `quarantine` / `restore`，写前备份并带 manifest。
- **保守合并**：`tools/merge_memories.py` 仅在文本高相似（默认阈值 0.90）时生成合并候选；`--apply` 使用新 id、标记成员 `merged`、先备份并遵守锁。
- **加密日记增强**：MCP 提供 `diary_write` / `diary_read` / `diary_list`；同一秒多次写入使用独占创建并自动追加序号，绝不覆盖旧条目。
- **更健壮的生产者**：抽取结果先落 `pending` 再逐文件提交；游标只推进到已成功提交的位置；连续失败会话进入隔离，文件变化或手动重试后恢复。

## 数据流

```text
DSH 会话文件
   └─ produce_short_term.py（短期记忆 / 情绪 / 人格 / 接续句）
          ├─→ short-term/*.md
          ├─→ persona.md / emotion-state.md / state/last_session.json
          ↓
DSH 工具调用 ──→ memory_system.py (MCP stdio)
   ├─ search_memory → long-term / mid-term / archive
   ├─ archive_write → archive/.../YYYY-MM/<标题>-<后缀>.md + INDEX.md
   ├─ diary_* → diary/YYYY-MM/*.md.dpapi
   └─ session_search → DSH 历史会话原文（只读索引 + 本地缓存）
                     │
consolidate_memory.py（周期整理）
   ├─→ long-term / mid-term 条目与 MEMORY-INDEX.md
   ├─→ SUGGESTIONS.md（待确认；只留最近 7 天）
   └─→ 衰减、降级、情绪衰减与状态文件
```

主模型不直接改持久记忆文件：读取走 MCP，写入走后台脚本或受控 MCP 工具。

## MCP 工具（11 个）

| 工具 | 作用 |
| --- | --- |
| `search_memory` | 跨长期/中期/归档统一检索；`query`、`scope`、`tag`、`detail=brief/full`、`limit`（默认 5，最大 20） |
| `get_memory_index` | 浏览或搜索某层索引，支持 `query` / `tag` / `offset` / `limit` |
| `archive_search` | 归档全文检索（扫描归档笔记正文） |
| `archive_read` | 读取归档笔记全文，限制在 `archive/` 内 |
| `archive_write` | 写归档笔记并更新总索引、月索引；总索引追加失败时清理孤儿文件 |
| `read_memory_entry` | 按 id 读取长期/中期记忆全文，并记录访问计数 |
| `read_emotion_state` | 读取当前情绪、风格、关系档案摘要与接续句 |
| `session_search` | 在 DSH 历史会话原文中检索（所有关键词 AND） |
| `diary_write` / `diary_read` / `diary_list` | Windows DPAPI 加密日记；列表不返回正文 |

`read_memory_entry`、`session_search` 等带状态写入的工具使用方式见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 记忆规则与治理

- **衰减**：每 **14 天**一个周期，置信度 × 0.8；长期低于 `0.35` 降级到 `mid-term`，中期低于 `0.20` 从索引移出并标 `archived`，文件保留。
- **容量降级**：长期索引超过上限时降级到中期；索引行仍指向原文件，`confidence` 不变并记录 `demotion_reason: capacity`。
- **访问刷新**：`read_memory_entry` 更新最近使用时间，使常用条目衰减更慢。
- **合并**：仅在明确预览并确认主题为同一事实后合并；不同版本约束或递进方案不应强行合并。
- **审计**：`python -X utf8 tools/govern_memory.py audit` 巡检索引/文件一致性、置信度分布、残留候选与治理备份占用。

常用治理命令：

```powershell
python -X utf8 tools/govern_memory.py audit
python -X utf8 tools/govern_memory.py rebalance --max-long-term 800            # 只读预览
python -X utf8 tools/govern_memory.py rebalance --max-long-term 800 --apply    # 先备份再执行
python -X utf8 tools/merge_memories.py --report merge.json                     # 只读预览
```

## 会话原文检索（session_search）

```powershell
python -X utf8 memory_system.py --search "关键词" --role user --limit 10
```

- 读取 `~/.dsh/sessions/**/session.v4.jsonl.zstd` 多帧压缩会话，只索引真实 `user` / `assistant` 文本，跳过推理、工具块与插件注入消息。
- 多关键词为 AND；可按 `role`、`session`、`days`、`limit` 过滤。
- 缓存位于 `state/session-cache/`，按 `mtime_ns + size` 失效，默认上限 200 份。

## 安装

需要 Python 3.11+；会话检索需要 Node 22+；Windows 加密日记依赖当前用户作用域的 DPAPI。

**Windows**

```powershell
powershell -ExecutionPolicy Bypass -File .\init_memory_system.ps1 -MemoryRoot <记忆数据目录>
# 先阅读 windows\README.md 的任务动作与权限说明
powershell -ExecutionPolicy Bypass -File .\windows\register-tasks.ps1 -Root <记忆数据目录>
```

**Linux / macOS / WSL**

```bash
bash ./init_memory_system.sh
sudo cp systemd/*.service systemd/*.timer /etc/systemd/system/
sudo systemctl enable --now memory-consolidate.timer memory-session-flush.timer
```

在 DSH 的 `cordis.patch.yml` 中挂载 MCP（路径换成你的实际目录）：

```yaml
- id: memory
  name: "@deepseek-ai/dsh-mcp-client"
  config:
    serverName: memory
    transport: stdio
    command: python
    args: ["<仓库目录>\\memory_system.py"]
```

再按需把 `MEMORY-POLICY.md` 的行为规范合并到你的 Agent 指令中。生产者/整理器使用的 LLM 凭证放在 `state/llm.json`（不入库），不要把真实密钥写入文档或测试。

## 测试

以下命令均在仓库根目录执行，测试只使用临时目录，不接触真实记忆：

```powershell
python -X utf8 -m unittest discover -s tests -q
python -X utf8 tests\smoke_mcp.py
python -X utf8 -m unittest tests.test_memory_search -v
```

## 目录结构

```text
.
├── memory_system.py          MCP stdio 服务端与 CLI 检索入口
├── memory_names.py           命名、摘要压缩、稳定后缀（纯函数）
├── consolidate_memory.py     后台整理、衰减、晋升与建议清单
├── produce_short_term.py     会话 → 短期记忆 / 情绪 / 人格
├── MEMORY-POLICY.md          Agent 行为规范
├── tools/                    retrieval、kb_sync、diary、govern、merge、session reader 等
├── tests/                    离线单元测试与 MCP 冒烟测试
├── windows/                  Windows 任务注册、静默启动、备份脚本
├── systemd/                  Linux timer/service
├── docs/                     ARCHITECTURE.md、OPERATIONS.md
├── long-term/ mid-term/ short-term/ archive/ diary/    运行时数据（不入库）
└── state/ logs/ backups/     运行时状态、日志与备份（不入库）
```

## 已知边界

- 单人单机设计，没有多用户隔离与跨文件数据库事务；并发一致性依靠文件锁、原子替换与巡检工具。
- 日记加密绑定 Windows 当前用户账号，换机或换账号无法解密；`diary.py export` 会明文落盘，只应在受控环境做灾备。
- 检索是关键词/索引规则与 BM25F 风格打分，不是向量语义检索；弱证据提示只建议核实，不等于事实已核验。
- 归档检索 `archive_search` 直接扫描笔记正文；索引一致性由 `kb_sync --check` 检查，月索引是给人浏览的派生视图。
- 「主动检索」取决于工具说明与调用方策略，代码不能强制模型每次回答前调用。
- 公开仓库不包含个人记忆条目、真实评估题或含隐私的基线报告；可用自己的只读语料做评估。

## 文档

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)：组件、文件格式、检索公式、接口契约与设计取舍。
- [docs/OPERATIONS.md](docs/OPERATIONS.md)：健康检查、日志排障、备份恢复、容量治理与验证清单。

## 许可

MIT，见 [LICENSE](LICENSE)。Copyright (c) 2026 dobelcraft404。