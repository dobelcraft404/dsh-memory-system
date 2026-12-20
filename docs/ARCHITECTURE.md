# 白盒架构（ARCHITECTURE）

面向维护者的实现说明。行号随代码演进可能漂移，以函数名与常量为准。

## 1. 组件与进程边界

| 组件 | 运行方式 | 输入 | 输出/状态 |
|---|---|---|---|
| `memory_system.py` | DSH 以 MCP stdio（JSON-RPC）拉起；也可 `--search` CLI | 工具调用 | 读各层；写归档、日记、访问计数、会话缓存 |
| `consolidate_memory.py` | `run-consolidate.ps1` 由任务计划程序触发 | short-term、索引、LLM（可选） | long/mid 索引与 frontmatter、SUGGESTIONS、情绪衰减、`state/last_run.json` |
| `produce_short_term.py` | `run-produce.ps1` 每 3 小时 | DSH 会话 zstd、`state/llm.json` | short-term、persona、emotion、last_session、`state/producer_state.json` |
| `tools/kb_sync.py` | Obsidian 插件/`run-kb-sync.ps1`/手动 | archive/*.md | 规范化 frontmatter、INDEX、manifest、备份 |
| `tools/govern_memory.py` | 手动/运维 | 索引、条目、残留清单 | 容量降级、隔离、治理备份与 manifest |
| `tools/merge_memories.py` | 手动 | long-term active 条目 | 合并新条目、成员标记 merged、索引更新、合并备份 |

MCP 服务无长驻守护进程；每次 DSH 连接即一个 Python 进程。后台写者与 MCP 读请求并发，靠文件级锁与原子替换保证单文件一致性，跨文件不是数据库事务。

## 2. 记忆层格式

索引统一 8 列：`id | title | type | tags | summary | confidence | updated_at | path`，位于 `<layer>/MEMORY-INDEX.md`，由 `consolidate_memory.INDEX_COLUMNS` / `render_index_row` / `parse_index_table` 维护。

### 2.1 文件命名 v2（`memory_names.py`）

- 三层条目文件均为 `<可读摘要>-<稳定后缀>.md`，日期和时间形 id 不再放进人类阅读的文件名；历史年月目录不变。archive 在 `archive/<domain>/<subdomain>/YYYY-MM/` 下，long/mid 在 `long-term/entries/`、`mid-term/entries/` 下（当前 mid 索引行指向仍在 `long-term/entries/` 的降级文件，`type=mid-term`），short 在 `short-term/` 下。
- 取名：archive 用 `title`；long/mid/short 优先 `summary`、缺少时退回 `title`；`archive_label` 会去掉前导标签与日期前缀。文件名主体压成单行、清理 Windows/Obsidian/尾随标点敏感字符，archive 上限 52 字符，其余 44 字符，总文件名不超过 96 字符；Windows 保留名加 `记忆-` 前缀。后缀稳定：普通日期形 id 取末尾 6 位十六进制；`producer-<sha256>` 与 `kb-…` 取 id 的 SHA-256 前 6 位，因此同一 id 重放映射到同一路径，同摘要不同 id 不冲突。
- `id` 仍是主键，完整保留在 frontmatter 与所有索引第一列；旧文件名与旧引用由 `tools/migrate_memory_names.py` 一次性迁移（默认 dry-run、`--apply` 先备份、`--rollback` 恢复、重复执行幂等）。新名字只是可读视图，任何逻辑不得从文件名反推 id 或日期。

### 2.2 frontmatter 格式

- 所有层都带 `date: YYYY-MM-DD`（本地日期，与 `created_at` 一致）以及完整 ISO `created_at`。`render_frontmatter` 按传入 dict 顺序序列化；新 archive 固定 `id,title,domain,subdomain,date,created_at,tags,summary,status`；新 short 固定 `id,title,type,date,created_at,updated_at,tags,summary,importance,source,status,producer`；新晋升 long 模板固定 `id,title,domain,subdomain,type,date,tags,summary,created_at,updated_at,status,confidence,sources,ttl_hours`。
- 长期条目主要字段：`id, title, domain, subdomain, type, date, tags(JSON 数组字符串), summary, created_at, updated_at, status, confidence, sources, ttl_hours`；整理器附加 `last_touched_at`、`decay_cycles`、`demoted_at`、`forgot_at`、`promoted_at` 等（以实际写者为准）。旧条目迁移只补 `date`（插在 `created_at` 前）并保留其余字段/顺序/正文，不整表重排；`_update_entry_meta` 等改写器首次遇到缺 `date` 的条目也会补齐。
- 容量降级（govern）：`type: mid-term`、`status: mid-term`、`demoted_at`、`demotion_reason: capacity`；`confidence` 数值不变。合并（merge）：成员 `status: merged`、`merged_into: <新id>`；新条目 `merged_from` 记录成员 id；索引中成员旧行全部移除。衰减、降级、容量调整、合并都保留既有 `date`。
- **摘要内容规则**：archive 自动摘要（`make_summary` 去 Markdown、压平、120 字符截断）与 long 晋升摘要（命题压平、120 字符）仍是抽取式截断，short `summary` 为 160 字符内单行；未改成 LLM 改写，不新增未陈述信息。
- short 历史文件从 `short-term/producer-<sha256>.md` 迁为 `<摘要>-<稳定后缀>.md`；内部 id 仍为 `producer-<sha256>`，由 `sha256(normalize(statement))` 内容寻址，同内容重放是覆盖式原子替换而非新文件，迁移幂等依赖这个稳定映射。旧日期命名已被 v2 替换，不要把旧文件名规则当作现行标准。

## 3. 生产者（抽取器）

- 发现 `~/.dsh/sessions/*/*/session.v4.jsonl.zstd`，按 mtime 升序。
- `tools/read_session.js`：扫描 zstd 帧边界逐帧解压，仅输出 `user/assistant` 的 `text` 块，跳过 `reasoning`、工具调用/结果，以及 `data.source.kind` 为非 `user` 的注入消息（时间上下文、情绪注入等）。单帧失败退出 1，生产者不得跨缺口推进游标。
- LLM：OpenAI 兼容 `POST {base_url}/chat/completions`，JSON 对象输出，`temperature=0.1`、`max_tokens=6000`；400/422 时去掉 `response_format` 重试一次。
- **两阶段提交**：一次调用产出 `memories / emotion_event / persona_update / session_note`；结果先写入 `state/producer_state.json` 的 `pending[key]`（含目标游标），再 `drain_pending` 逐文件写入并记 `seen`；崩溃可续写，不会丢段。
- 候选过滤：`statement` 长度 12–800、敏感信息正则（`sk-…`、`Bearer …`、`password: …`、长 base64 块）丢弃、`importance < 0.6` 丢弃、同规范化文本去重；单会话最多 6 条、单轮最多 10 条，超出留在 pending/下次。
- 失败：同签名（mtime_ns,size）连续失败 3 次进 `quarantine`；文件变化自动解除；`--retry-quarantined` 手动清空。长会话模型返回 0 条时重试一次。
- `persona.md` 整篇重写，prompt 写「≤2000 字」但代码 `MAX_PERSONA_CHARS=1600` 截断（已知不一致）；`emotion-state.md` 带强度与 24h TTL；`state/last_session.json` 存接续句。
- 计划任务退出码：2 参数/依赖缺失、4 找不到 node、3 运行异常、1 有失败。

## 4. 整理器（consolidate）

- 单实例：`ProcessLock(root/.consolidate.lock)`（Windows `msvcrt.locking`、POSIX `flock`，非阻塞，被占用则本次跳过并退出 0）。
- 幂等：`state/last_run.json` 记 `last_success_at`、`last_stats`、`processed`（仅保留最近 500 条短记忆）；6 小时窗口内 `daily/session-flush` 相同逻辑只跑一次；`--force` 绕过窗口，`--dry-run` 不取锁不写盘。
- 顺序：扫描短记忆 → 读长期索引 → 规则/LLM 判断 → 写 `SUGGESTIONS.md` 候选 → 情绪衰减 → 记忆衰减 → archive inbox → 追加/7 天清理建议 → 保存 `last_run.json`。
- 对新候选：规范化相等或 `SequenceMatcher ≥ 0.85` 视为重复；同实体但否定/数字不同视为冲突；同实体同极性不同数字视为更新；冲突/更新不自动写入，进建议清单；新事实置信度 ≥0.75 才自动晋升长期。
- 规则置信度：基础 0.55 + 确定词 0.15 + 长度 0.05，上限 0.75。LLM 不可用时回退规则。历史单轮最长约 518 秒，计划任务上限 30 分钟。
- 衰减：`MEMORY_DECAY_TTL_DAYS=14`、`FACTOR=0.8`、`LONG_TERM_DEMOTE_BELOW=0.35`、`MID_TERM_FORGET_BELOW=0.20`。曾被访问的条目按 `state/memory_access.json` 刷新并覆盖 `updated_at`（会丢弃周期余数，属已知精度/语义折衷）；降级写 mid 索引（type=mid-term）并改 frontmatter；遗忘仅从 mid 索引移除并标记 archived，文件保留。
- 写入工具：`atomic_write_text`（同目录临时文件+fsync+`os.replace`）、`locked_write_text`（路径哈希锁+原子写）、`file_lock`、`write_memory_index`（整表重建）。

## 5. 检索内核（tools/retrieval.py + memory_system.search_memory）

### 5.1 单文档打分（BM25F 风格）

- 字段权重/长度饱和系数：`title(4.2,0.35) tags(3.2,0.25) summary(2.1,0.55) body(1.0,0.75) taxonomy(0.25,0.30)`。
- 查询分析：NFKC+casefold；中文问句去元词/疑问词；按“的”切段；元词权重 ×0.2、单字 ×0.35、bigram 权重 1；同义词组变体 ×0.85 共享 concept；课程缩写别名（高数→高等数学等）×0.75；ASCII 词 ×1.4；位置类问句（哪/哪里/路径…）正文有路径时 ×1.28。
- 文档侧：CJK 连续段 unigram+bigram 各 +1；字段内词频 tf；`idf=ln(1+(N-df+0.5)/(df+0.5))`；`pseudo_tf += boost*tf/(0.05+1-b+b*len/avg_len)`；`contrib=weight*idf*pseudo_tf*(k1+1)/(pseudo_tf+k1)`，`k1=1.2`。
- `coverage = matched_weight/total_weight`（按 concept 权重和），`<0.34` 丢弃。
- 短语加成：title/tags 1.0、summary 0.6、body 0.35；`score = raw_score*(0.45+0.55*coverage)*(1+0.30*phrase_strength)`，先 round(score,3)。
- 排序 `(-score, -updated_at, key)`；输出 `score/coverage/matched_in/matched_terms(≤10)/snippet`。

### 5.2 跨层合并（search_memory）

- 每层分别给索引行（long/mid）或归档笔记（archive）打分，取该层 `top_score`，`layer_relative=round(score/top_score,4)`。
- `cross_score = round(coverage² * (0.5+0.5*layer_relative) * min(1, score/ln(1+layer_size)), 4)`；`layer_size` 取该层文档数（归一层避免长层压制短层），归档 N 的口径以 `kb_sync.fulltext_search` 返回为准。
- 三层结果按 `(-cross_score, layer_order{long-term:0, mid-term:1, archive:2}, rank)` 排序；记录本轮原始最高分 `top_cross`，过滤条件为**同时满足** `cross_score >= top_cross * 0.5` 与绝对噪声下限 `cross_score >= 0.10`，全丢时重新令 `top_cross = 0`，再取前 `limit`（默认 5，最大 20）。没有候选或 `top_cross <= 0` 时不生成提示；过滤后最高分 `> 0 且 < 0.30` 时附 `weak_note`，提示把它当线索、读全文核实、不要据此编造。`count` 为门槛后候选数，`returned` 为实际返回数，`counts_by_layer` 仍是各层原始候选计数，`limit` 是请求上限而不是实际输出量。绝对下限用于剔除只撞到一个常见虚词的噪声（实测泛问天气曾命中 0.066 分的无关日记；0.10 以上的较弱真命中仍保留并标弱）。
- 记忆层文档正文经 `_searchable_memory_body` 清洗：去掉重复的 H1/摘要、`## 来源`、`## 说明` 等非知识噪音；索引的 title/tags/summary 优先作为字段值。
- 进程内缓存：`_RETRIEVAL_MODULE` 缓存检索内核模块对象；`_RETRIEVAL_ROOT_CACHE` / `_RETRIEVAL_TARGET_CACHE`（键 `(str(root), relative_path)`）缓存已 resolve 且通过 archive 越界校验的目标路径，越界路径缓存为 `None`、不读外部文件；目标缓存超过 20000 项清空。`_RETRIEVAL_DOC_CACHE` 键为校验后的绝对路径，值带 `(mtime_ns,size)` 签名，每次检索仍 `stat` 核对，正文改后自动重建 tokens；索引元数据单独变更而文件未改时可能读到旧字段（已知边界，重启 MCP 进程即清空）。

### 5.3 接口返回要点

- `search_memory`：`{ok, query, scope, detail, count, returned, limit, counts_by_layer, results[, weak_note][, hint]}`。`detail` 默认 `brief`，每条只含 `id,source,title,snippet,cross_score`（archive 项另含 `path`）；`detail="full"` 保留完整诊断字段：`id,title,type,tags,summary,confidence,updated_at,path,source,layer,rank_in_layer,layer_relative,cross_score,score,coverage,matched_in,matched_terms,snippet` 等（归档项 `matched_in` 为字符串，记忆项为列表；归档项不保证带 confidence）。`tag` 为精确（大小写不敏感）标签过滤，记忆层在索引行 tags 上过滤、归档经 `kb_sync.fulltext_search(..., tag=...)` 在文档 payload tags 上过滤，三个层统一生效。
- `get_memory_index`：`ok,memory_type,index_path,count,matched,returned,offset,limit,has_more,query,tag,mode,entries`；`limit` 1..200，默认 40；无 query 为浏览模式无 score。
- 零结果带 `hint`；非法参数/未知工具 `invalid_argument`；越界路径 `path_outside_archive` / `path_outside_diary`；不存在 `file_not_found` / `diary_not_found` / `not_found`。

## 6. 归档与 kb_sync

- `archive_write` 校验 domain/subdomain 等后写 `archive/<domain>/<subdomain>/YYYY-MM/<标题摘要>-<6位后缀>.md`（`open("x")` 不覆盖，同名加 `-2` 等），再更新 `archive/INDEX.md` 与所在月 `INDEX.md`；临界区锁 `.locks/archive.lock`，总索引追加失败则清理刚写的孤儿笔记；月索引是派生视图，刷新失败只记告警不回滚笔记，由下次 `kb_sync` 自愈。返回新增 `date` 字段。
- **月文件夹索引（摘要的摘要）**：`kb_sync.render_month_index` 是纯函数：按 `created_at,id` 倒序，从当月归档行输出标题/分类、条数、日期跨度、返回总索引由相对层级计算的链接、前 6 个高频标签；“摘要的摘要”把每条 `summary` 经 `memory_names.condense_summary(summary,title,40)` 压成微摘要（取首句/≤40字符/优先在逗号顿号冒号或空格处收口），用分号拼成本月速览；记忆清单保留 Obsidian 双链（遇到 `#^[]|` 等敏感文件名退回普通标题文本）、原标题、日期、原摘要、标签、非 active 状态与 id。`refresh_month_index` 在持锁时写单月文件，`build_folder_index_state` 汇总全部期望文件并识别 changed/stale；只管理带自动生成标记的月 `INDEX.md`，不碰用户自定义文件。
- `kb_sync --apply` 取 `.locks/kb_sync.lock` + `.locks/archive.lock`，让 Obsidian 笔记 frontmatter/摘要在 `archive/INDEX.md`、各月 `INDEX.md`、`state/kb_index_manifest.json` 中一致；未知新笔记分配 `kb-…` id 并自动摘要；手写 summary 不覆盖（`summary_auto: false`）；重命名保留 id；重复 id/非 UTF-8 抛 `SyncError` 且不写。每次 apply 先备份改动文件（含将被修改/删除的月索引）到 `backups/kb_sync/<ts>-<pid>/`，保留最近 60 份；失败无自动回滚，需手工从备份恢复。Obsidian 人工新建的笔记保留用户命名，`kb_sync` 不强行按标题改名；MCP `archive_write` 才自动套用 v2 文件名。
- `--check` 只读报告漂移（含月索引缺失/过期/失效，有漂移退出 1）；`--search` 只读全文检索；`fulltext_search(root, query, limit, tag="")` 返回命中笔记与 snippet，非空 `tag`（逗号分隔）先按 payload tags 精确过滤再排序。月索引是给人浏览的派生索引，`archive_search` 仍扫描笔记正文与总索引，不把月索引当知识正文。

## 7. 日记（DPAPI）

- `tools/diary.py` 用 ctypes 调 `crypt32.CryptProtectData/CryptUnprotectData`，当前 Windows 用户作用域、无额外熵、无 UI 提示；密文 JSON `{created_at,title,body}` 写入 `diary/YYYY-MM/YYYY-MM-DD_HHMMSS[_N].md.dpapi`，`open("xb")` 独占创建不覆盖。
- MCP 层限制：路径必须解析到 `diary/` 内、title ≤200、正文 ≤256KiB、list limit 1..100；`diary_list` 不返回正文。CLI 本身无目录边界检查，直接调用者自负；`export` 默认明文写 `./diary-plain`，仅灾备显式使用。

## 8. 会话检索

`session_search` 按 mtime 倒序扫描最多 200 个会话文件，调 Node `read_session.js` 解压，查询按空白/逗号/分号切成 token 后**全部 AND** 做不区分大小写子串匹配；短语命中 score=3.0，否则 `1+0.5*len(tokens)`；snippet 160 字符，按时间/seq 倒序；磁盘缓存 `state/session-cache/<sha1前16>.json(+.meta.json)` 上限 200。噪声注入已被 read_session.js 过滤。

## 9. 设计取舍与已知缺陷

| 主题 | 现状 | 影响/方向 |
|---|---|---|
| 跨文件一致性 | 单文件原子写 + 锁，非事务 | 索引与正文极端崩溃时可能短暂漂移，用 `govern_memory.py audit` / `kb_sync --check` 巡检 |
| 衰减刷新 | 覆盖 `updated_at`、丢弃周期余数 | 降级时点被推后；容量降级用 `demotion_reason` 区分 |
| 置信度精度 | 条目 4 位小数，索引 2 位小数；衰减按索引值计算 | 多次衰减有舍入误差 |
| 归档 `archive_search` | 直接扫描正文 | 与旧文档“只查索引”不一致；索引一致性靠 kb_sync |
| Producer prompt | persona 写 ≤2000 字，代码截 1600 | prompt 文本待收敛到 1600 |
| 旧测试脚本 | check_decay_access/check_self_state 硬编码 6 工具 | 已过时，不纳入自动化；保留作历史参考 |
| 生产者/会话检索测试 | 仓库原缺 `test_producer_guards.py`、`test_session_search.py` | 仍是覆盖缺口，后续优先级高 |
| 合并工具 | 旧版覆盖最新成员并保留旧行，已重写 | 新阈值 0.90、纯文本相似、新 id、备份、锁、回归测试 |

## 10. 验收对照（本题三项）

| 要求 | 证据 |
|---|---|
| 残留隔离 | `govern_memory.py quarantine --apply` 移动 29 项/4,883,426 B 到 `<backup-root>/quarantine/20261219-164732`；事后 audit residue=0；`tests/test_govern_memory.py` 覆盖只移残留、不动活跃文件、可 restore |
| 合并工具修复 | `tools/merge_memories.py` 重写；`tests/test_merge_memories.py` 3 项断言 dry-run 零写、新 id active、全体成员 merged、索引无重复/无旧行、备份 manifest；真实预览阈值 0.90 得 0 簇，不强行合并 |
| 长期不再无限膨胀 | `rebalance --max-long-term 800 --apply`：long 1172→800，mid 0→372；audit 唯一 id、零缺失、零孤儿；跨层检索对降级条目仍可命中（mid 层 Top1 示例） |
| 中期层真正承担筛选 | 372 条 `type/status=mid-term`、`demotion_reason=capacity`、置信度不变；`tests/test_govern_memory.py` 回滚后字节一致 |
| 30 题评估 | 作者本地私有只读评估集（未随仓库发布）30 题：Hit@1 .933、Hit@5 1.000、MRR@5 .967、nDCG@5 .975，全部过门槛 |
| 文档质量 | 本文件、OPERATIONS、README 重写；旧规范文件未动并明确标注漂移点 |

## 11. 命名 v2、格式补齐与月摘要索引（2026-12-19 晚）

| 要求 | 实现与验收 |
|---|---|
| 文件名体现内容、日期不进名字、目录规则不变 | `memory_names.py` 统一 `archive_filename/entry_filename`；`archive_write`、`produce_short_term.write_entry`、`consolidate_memory.promote_candidate` 全部接入；年月目录（如 2026-12）保持原样；`test_memory_naming_v2.py` 覆盖清洗/稳定后缀/同摘要不冲突/幂等。 |
| 摘要的摘要 | 每个 YYYY-MM 归档文件夹有自动生成的 `INDEX.md`：本月速览（微摘要串联）+ 带原摘要与双链的记忆清单；`archive_write` 即时刷新，`kb_sync --apply` 全量收敛，`--check` 校验漂移。真实数据 9 个文件夹、33 条全部入索引且链接无失效。 |
| 长期/短期记忆格式 | 所有层补齐 `date`；旧 archive 在真实 `kb_sync --apply` 中 33 篇 frontmatter 规范化；新写入模板含 `date`；`_update_entry_meta` 对旧 long 首次改写补 `date`；short 迁移统一稳定幂等元数据；索引行路径同步新文件名，overall audit 1994 条唯一、错误 0。 |
| 可回滚 | 真实全量改名前备份在 `<backup-root>/memory-names/20261219-171147`；`kb_sync --apply` 自身备份在 `backups/kb_sync/<timestamp>-<pid>`；迁移脚本支持 `--rollback <备份目录>`。 |
| 自动化验证 | `python -m unittest discover -s tests` 48 项通过（新增 11 项命名/迁移/月索引）；`kb_sync --check --json` 零漂移；再做 smoke 与 eval 只读复验。 |

## 12. 检索 v3：省上下文、低延迟、更精准（2026-12-19）

目标来自用户：减少检索上下文、加快模型检索记忆的速度，并让模型更主动地做针对性检索、结果更精确。改动前完整备份：`backups/retrieval_v3_<timestamp>`（含 `memory_system.py`、`tools/retrieval.py`、`tools/kb_sync.py`、`tests`、`evals`、文档；真实记忆数据未改）。

| 维度 | 实现 |
|---|---|
| 少占上下文 | `search_memory` 默认 `detail=brief, limit=5`，只返 `id/source/title/snippet/cross_score`（archive 加 `path`）；`detail=full` 才返回完整元数据，保留给诊断与旧调用兼容。相对证据门槛裁掉低于本轮最高分一半的弱尾项，绝对噪声下限（0.10）剔除低分虚词碰撞，返回数下降而非硬截断答对所必需的同分候选。 |
| 低延迟 | `_retrieval_module()` 只导入一次；已校验的 root/目标路径缓存，越界路径记 `None`；每次仍用 `(mtime_ns,size)` 核对正文缓存，改文件立即刷新。N=1172 条语料下，提速来自避免每条候选重复路径解析/导入，而非跳过打分或缩小候选。 |
| 更精准的过滤 | `search_memory(tag=...)` 精确、大小写不敏感、匹配完整标签，三层统一过滤；记忆索引行在前、归档 payload 在 `kb_sync.fulltext_search` 内。`scope` 仍可缩小层；query 语义规则未改，未对 30 题调参。 |
| 弱证据与空结果 | 过滤后最高分 `top_cross < 0.30` 附 `weak_note`；零结果/弱结果都有明确证据使用说明，`cross_score` 声明为同一返回内的相对排序而非置信度。工具说明（schema/descriptions）重写为主动触发清单、2~5 个核心实词、先短后长、有限轮次、读全文核实；`MEMORY-POLICY.md` 第 5/6 节同步。 |
| 回归测试 | `tests/test_memory_search.py` 新增 `UnifiedSearchV3Tests` 6 项，覆盖 brief/full 契约、tag 精确与跨层、相对门槛裁尾、绝对噪声下限区分噪声/弱真命中、弱提示/空结果不误导、正文更新刷新与越界不读。`python -m unittest discover -s tests` 共 54 项 OK；`tests/smoke_mcp.py` 全过；`tools/kb_sync.py --check` 零漂移。 |

### 12.1 可复测数据（2026-12-19，本机同一会话）

- **质量/相关性**：私有只读评估集 30 题（scope=all, k=5）前后完全一致：Hit@1 0.933、Hit@3/5 1.000、MRR@5 0.967、nDCG@5 0.975；long-term n=28 Hit@1 0.964/MRR@5 0.982；mid-term n=2 Hit@1 0.500/MRR@5 0.750；q01、q12 仍排第 2。改动前后原生返回条数：77→38，平均 2.57→1.27，最多 5→3。
- **载荷体积（30 题，k=5，同一评估集）**：旧 rich 富元数据 avg compact 2746.8 B（总计 82405 B）/ pretty 3491.8 B；新 brief 精简 avg compact 707.0 B（总计 21209 B，−74.3%）/ pretty 832.8 B（总计 24983 B，−76.1%）；新 full 完整元数据但经门槛裁剪 avg compact 1448.7 B（−47.3%）/ pretty 1844.3 B（−47.2%）。这是工具返回 JSON 字节数，不含模型 tokenizer 换算与对话其余开销；中文 token 比字节更省，未实测 tokenizer 计数。30 题中 3 道弱提示题：q04、q22、q25；其余无弱提示。
- **延迟（4 题 q01/q12/q22/q25，独立进程，旧备份对比最终代码；原始报告见作者本地评估记录）**：旧 rich/limit8：冷 1253.0 ms，热中位 957.0 ms；新 brief/limit5（含 0.10 下限的最终复跑）：冷 726.0 ms，热中位 53.4 ms；新 full/limit8：冷 719.8 ms，热中位 53.9 ms。说明热调用提速来自模块/路径/正文签名缓存，即使保留完整字段仍约 54 ms；冷调用耗时约下降 42%（约 1.73×）。单机单次运行，非多轮多机 benchmark，磁盘缓存/机器负载会影响绝对值。

### 12.2 行为与边界

- **“更主动”是可引导而非可强制**：MCP 能改的是工具说明、参数与返回的证据提示；模型是否在回答前调用仍由 DSH 主模型/提示词/入口规则决定。未修改 `~/.dsh/AGENTS.md`（用户自行维护）；本次没有做“主动检索率/任务成功率”的 A/B 实测，不能承诺模型必然每次触发。
- **精确性边界**：排序内核/权重/覆盖率阈值没有变，所以排序指标前后相同是预期；精确性提升体现为更少弱尾结果占位、明确弱证据时需核实、tag 可精确过滤、需要精确事实时引导读全文。若 Ground truth 本身错误或用户问题含糊，检索仍可能给出次优候选。
- **已知取舍与后续**：`brief.snippet` 仍是截断片段，精确数字/路径必须读全文核实；`weak_note` 阈值 0.30、相对系数 0.5、绝对下限 0.10 为保守默认（由开发集回归与真实探针观察定，未做大规模调参；0.10 低于实际 30 题所有被保留候选，故该开发集排序/返回数不变）；`full` metadata 与索引文件版本分离仍可能在“索引行元数据变但文件未变”时短暂陈旧；后续若建立主动率评估，可在真实任务日志中统计“触发率、首查命中、重查次数、总读入 tokens、答错/无据编造率”，再据数据微调。长期/会话检索仍可能扫描较多原文，本次只优化统一 `search_memory`。
