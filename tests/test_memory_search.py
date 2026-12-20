#!/usr/bin/env python3
"""Retrieval quality tests for long/mid-term memories and archive notes.

Run: python -X utf8 -m unittest tests.test_memory_search -v
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import memory_system as ms  # noqa: E402


class MemorySearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="memory-search-test-"))
        ms.ensure_layout(self.root)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def add_memory(
        self,
        entry_id: str,
        title: str,
        summary: str,
        body: str,
        *,
        tags: list[str] | None = None,
        memory_type: str = "long-term",
        updated_at: str = "2026-12-01T10:00:00+08:00",
        confidence: float = 0.9,
    ) -> None:
        tags = tags or []
        rel = f"{memory_type}/entries/{entry_id}.md"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        tag_json = "[" + ", ".join(ms.yaml_quote(tag) for tag in tags) + "]"
        path.write_text(
            "---\n"
            f"id: {ms.yaml_quote(entry_id)}\n"
            f"title: {ms.yaml_quote(title)}\n"
            f"type: {ms.yaml_quote(memory_type)}\n"
            f"tags: {tag_json}\n"
            f"summary: {ms.yaml_quote(summary)}\n"
            f"updated_at: {ms.yaml_quote(updated_at)}\n"
            f"confidence: {confidence}\n"
            "---\n\n"
            f"# {title}\n\n{body}\n",
            encoding="utf-8",
            newline="\n",
        )
        index = self.root / memory_type / "MEMORY-INDEX.md"
        text = index.read_text(encoding="utf-8")
        if not text.endswith("\n"):
            text += "\n"
        row = (
            f"| {entry_id} | {ms.one_line(title)} | {memory_type} | {','.join(tags)} | "
            f"{ms.one_line(summary)} | {confidence} | {updated_at} | {rel} |\n"
        )
        index.write_text(text + row, encoding="utf-8", newline="\n")

    def search(self, query: str, **extra) -> dict:
        args = {"memory_type": "long-term", "query": query, "limit": 5}
        args.update(extra)
        return ms.get_memory_index(self.root, args)

    def test_natural_language_chinese_question_matches_without_spaces(self) -> None:
        self.add_memory(
            "id-identity",
            "小林的固定身份信息",
            "学号 2024000001，专业计算机科学与技术。",
            "回答身份问题时要使用固定学号，不要猜测。",
            tags=["身份"],
        )
        self.add_memory("id-tcp", "TCP 拥塞控制", "慢启动与拥塞避免。", "拥塞窗口按指数增长。")
        result = self.search("我的学号是多少")
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["entries"][0]["id"], "id-identity")
        self.assertGreater(result["entries"][0]["score"], 0)
        self.assertTrue(result["entries"][0].get("matched_in"))
        self.assertTrue(result["entries"][0].get("snippet"))

    def test_body_only_detail_is_found_and_snippet_shows_context(self) -> None:
        self.add_memory(
            "id-network",
            "校园网环境确认",
            "已确认相关结论。",
            "办公区有线口是千兆，夜间二十三点后断网，这是之前确认过的结论。",
            tags=["校园网"],
        )
        self.add_memory("id-other", "概率论笔记", "条件概率与全概率公式。", "贝叶斯公式用于更新后验概率。")
        result = self.search("办公区什么时候断网")
        self.assertEqual(result["matched"], 1)
        top = result["entries"][0]
        self.assertEqual(top["id"], "id-network")
        self.assertIn("body", top.get("matched_in", []))
        self.assertIn("断网", top["snippet"])
        self.assertLessEqual(len(top["snippet"]), 150)

    def test_question_words_are_ignored_and_full_coverage_ranks_first(self) -> None:
        self.add_memory(
            "id-college",
            "学院名称变更记录",
            "学院已改名为信息科学与技术学院。",
            "填表时使用新学院名称。",
            updated_at="2026-11-01T10:00:00+08:00",
        )
        self.add_memory(
            "id-minecraft",
            "Minecraft 改名记录",
            "改名只影响显示名称。",
            "改名 改名 改名 改名 改名 改名 改名 改名 改名 改名，和游戏模组有关。",
            updated_at="2026-12-15T10:00:00+08:00",
        )
        result = self.search("学院改名叫什么了")
        self.assertEqual(result["entries"][0]["id"], "id-college")

    def test_common_course_abbreviation_expands_to_full_name(self) -> None:
        self.add_memory(
            "id-math",
            "未通过课程：高等数学（下）",
            "高等数学（下）六学分，目前仍未通过。",
            "补考安排要关注教务通知。",
            tags=["学业"],
        )
        self.add_memory("id-other", "数据结构笔记", "树与图的遍历。", "深度优先搜索使用栈。")
        result = self.search("高数")
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["entries"][0]["id"], "id-math")
        self.assertIn("高等数学", result["entries"][0]["snippet"])

    def test_query_mode_ranks_by_relevance_not_only_by_recency(self) -> None:
        self.add_memory(
            "id-old-relevant",
            "空区查找器并行优化",
            "切片扫描改为 parallelStream 后速度明显提高。",
            "空区查找器为什么快：串行扫描是瓶颈，并行后吞吐提高。",
            updated_at="2026-11-01T10:00:00+08:00",
        )
        self.add_memory(
            "id-new-noise",
            "日常随记",
            "今天路过一片空区，保存了几张图。",
            "空区里只有草地，没有别的。",
            updated_at="2026-12-16T10:00:00+08:00",
        )
        result = self.search("空区查找器为什么快")
        self.assertEqual(result["entries"][0]["id"], "id-old-relevant")
        self.assertEqual(result["mode"], "ranked")

    def test_tag_filter_is_hard_constraint_and_pagination_follows_ranking(self) -> None:
        self.add_memory("id-a", "路由实验报告一", "路由实验第一份报告。", "静态路由配置。", tags=["网络"])
        self.add_memory("id-b", "路由实验报告二", "路由实验第二份报告。", "动态路由配置。", tags=["网络"])
        self.add_memory("id-c", "路由实验报告三", "路由实验第三份报告。", "路由重分发。", tags=["归档"])
        page1 = self.search("路由实验报告", tag="网络", limit=1, offset=0)
        page2 = self.search("路由实验报告", tag="网络", limit=1, offset=1)
        self.assertEqual(page1["matched"], 2)
        self.assertEqual(page1["returned"], 1)
        self.assertTrue(page1["has_more"])
        self.assertEqual(page2["returned"], 1)
        self.assertFalse(page2["has_more"])
        self.assertNotEqual(page1["entries"][0]["id"], page2["entries"][0]["id"])
        self.assertTrue(all("网络" in entry["tags"] for entry in page1["entries"] + page2["entries"]))

    def test_zero_hits_are_explicit_and_include_hint(self) -> None:
        self.add_memory("id-a", "TCP 拥塞控制", "慢启动。", "拥塞窗口。")
        result = self.search("量子引力不存在")
        self.assertEqual(result["matched"], 0)
        self.assertEqual(result["entries"], [])
        self.assertTrue(result.get("hint"))

    def test_browse_mode_without_query_keeps_newest_first_and_no_ranking_fields(self) -> None:
        self.add_memory("id-old", "旧条目", "旧摘要。", "旧正文。", updated_at="2026-11-01T10:00:00+08:00")
        self.add_memory("id-new", "新条目", "新摘要。", "新正文。", updated_at="2026-12-16T10:00:00+08:00")
        result = ms.get_memory_index(self.root, {"memory_type": "long-term", "limit": 5})
        self.assertEqual([entry["id"] for entry in result["entries"]], ["id-new", "id-old"])
        self.assertEqual(result["mode"], "browse")
        self.assertNotIn("score", result["entries"][0])

    def test_mid_term_layer_uses_same_natural_language_retrieval(self) -> None:
        self.add_memory(
            "id-mid",
            "在线评测系统语言限制",
            "在线评测系统只允许 C++17，不支持 Python。",
            "提交前确认编译器版本。",
            memory_type="mid-term",
        )
        result = ms.get_memory_index(self.root, {"memory_type": "mid-term", "query": "在线评测能用 Python 吗", "limit": 5})
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["entries"][0]["id"], "id-mid")

    def test_location_question_prefers_note_with_concrete_path(self) -> None:
        self.add_memory(
            "id-path",
            "天文期末答案与解析",
            "天文期末答案和一句话解析已整理在 E:/study/astronomy-final-answers.md。",
            "文件里是按题号排列的单选题答案。",
            tags=["天文"],
        )
        self.add_memory(
            "id-annotation",
            "天文期末答案勘误",
            "天文期末答案文件末尾标注了10道存疑题。",
            "天文期末答案第64题把 Eddington 写成了爱因斯坦。",
            tags=["天文"],
        )
        result = self.search("天文期末答案在哪里")
        self.assertEqual(result["entries"][0]["id"], "id-path")
        self.assertIn("astronomy-final-answers.md", result["entries"][0]["snippet"])

    def test_plain_name_question_matches_renamed_synonym(self) -> None:
        self.add_memory(
            "id-college",
            "小林所在学院名称",
            "小林所在学院已定名为「信息科学与技术学院」。",
            "写材料时不再使用旧学院名。",
            tags=["学院"],
        )
        self.add_memory(
            "id-minecraft",
            "Minecraft 改名记录",
            "游戏方改名只影响显示名称。",
            "与学校无关。",
            updated_at="2026-12-15T10:00:00+08:00",
        )
        result = self.search("学院现在叫什么名字")
        self.assertGreaterEqual(result["matched"], 1)
        self.assertEqual(result["entries"][0]["id"], "id-college")

    def test_meta_words_do_not_promote_tag_only_noise(self) -> None:
        self.add_memory(
            "id-ensp-real",
            "eNSP 实验收尾",
            "做完 eNSP 实验后不关闭软件，保留配置以便查看。",
            "下一次继续使用同一实验环境。",
            tags=["eNSP"],
        )
        self.add_memory(
            "id-tag-noise",
            "报告撰写注意事项",
            "撰写报告时的通用提醒。",
            "写实验报告要排版整齐，注意事项如下。" * 6,
            tags=["实验报告", "注意事项"],
            updated_at="2026-12-15T10:00:00+08:00",
        )
        result = self.search("做 eNSP 实验的注意事项")
        self.assertGreaterEqual(result["matched"], 1)
        self.assertEqual(result["entries"][0]["id"], "id-ensp-real")

    def test_searchable_body_drops_rendered_title_summary_and_boilerplate(self) -> None:
        raw = (
            "\n# 提示词模板\n\n摘要里有自动化生成的套话。\n\n"
            "真实正文只保留这里的关键词：路由实验五报告。\n\n"
            "## 来源\n\n来源区才出现的词：量子纠缠。\n\n## 说明\n\n本条由后台整理脚本自动晋升。\n"
        )
        cleaned = ms._searchable_memory_body(raw, "提示词模板", "摘要里有自动化生成的套话。")
        self.assertIn("路由实验五报告", cleaned)
        self.assertNotIn("自动化生成的套话", cleaned)
        self.assertNotIn("量子纠缠", cleaned)
        self.assertNotIn("后台整理脚本", cleaned)


class UnifiedSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="unified-search-test-"))
        ms.ensure_layout(self.root)
        MemorySearchTests.add_memory(
            self,
            "id-memory",
            "记忆系统安装位置",
            "记忆系统安装在 D 盘。",
            "完整路径是 D:\\dsh-memory-system，配置在数据目录中。",
            tags=["记忆系统"],
        )
        ms.archive_write(
            self.root,
            {
                "title": "记忆系统的备份策略",
                "domain": "computer-science",
                "subdomain": "tooling",
                "content": "记忆系统改动前先备份，备份目录放在 backups 下，便于回滚。",
                "tags": ["记忆系统", "备份"],
            },
        )
        ms.archive_write(
            self.root,
            {
                "title": "路由交换实验五报告说明",
                "domain": "computer-science",
                "subdomain": "networking",
                "content": "第五次路由实验的报告要求和文件命名规则。",
                "tags": ["路由", "实验报告"],
            },
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_unified_search_merges_memory_and_archive_with_source_labels(self) -> None:
        handler = ms.TOOL_HANDLERS.get("search_memory")
        self.assertIsNotNone(handler, "search_memory 应注册为 MCP 工具")
        result = handler(self.root, {"query": "记忆系统装在哪里", "limit": 8})
        self.assertTrue(result["ok"])
        sources = {hit["source"] for hit in result["results"]}
        self.assertEqual(sources, {"long-term", "archive"})
        memory_hit = next(hit for hit in result["results"] if hit["source"] == "long-term")
        self.assertEqual(memory_hit["id"], "id-memory")
        self.assertIn("D:\\dsh-memory-system", memory_hit["snippet"])
        self.assertEqual(result["counts_by_layer"]["long-term"], 1)
        self.assertEqual(result["counts_by_layer"]["archive"], 1)
        # Results are ordered by a layer-independent calibrated score, not by
        # raw BM25F (whose IDF depends on each layer's corpus size).
        scores = [hit["cross_score"] for hit in result["results"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_cross_layer_order_follows_calibrated_relevance(self) -> None:
        fake = SimpleNamespace(root=self.root)
        MemorySearchTests.add_memory(
            fake,
            "id-strong",
            "记忆系统安装路径",
            "记忆系统装在哪里：记忆系统安装在 D:\\dsh-memory-system，记忆系统配置也在该目录。",
            "记忆系统安装路径已确认，记忆系统装在哪里的答案就是 D:\\dsh-memory-system。"
            "查记忆系统装在哪里看这一条：记忆系统位于 D:\\dsh-memory-system。",
            tags=["记忆系统", "安装位置"],
        )
        handler = ms.TOOL_HANDLERS["search_memory"]
        result = handler(self.root, {"query": "记忆系统装在哪里", "limit": 8})
        self.assertEqual(result["results"][0]["id"], "id-strong")
        self.assertEqual(result["results"][0]["source"], "long-term")
        self.assertIn("D:\\dsh-memory-system", result["results"][0]["snippet"])
        scores = [hit["cross_score"] for hit in result["results"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_scope_limits_results_to_one_layer(self) -> None:
        handler = ms.TOOL_HANDLERS["search_memory"]
        archive_only = handler(self.root, {"query": "路由实验报告保存在哪里", "scope": "archive"})
        self.assertGreaterEqual(archive_only["returned"], 1)
        self.assertTrue(all(hit["source"] == "archive" for hit in archive_only["results"]))
        self.assertEqual(archive_only["results"][0]["title"], "路由交换实验五报告说明")
        mid_only = handler(self.root, {"query": "路由实验", "scope": "mid-term"})
        self.assertEqual(mid_only["returned"], 0)

    def test_invalid_scope_or_empty_query_is_rejected(self) -> None:
        handler = ms.TOOL_HANDLERS["search_memory"]
        with self.assertRaises(ms.ToolFailure):
            handler(self.root, {"query": "   "})
        with self.assertRaises(ms.ToolFailure):
            handler(self.root, {"query": "记忆", "scope": "bogus"})


class UnifiedSearchV3Tests(unittest.TestCase):
    """brief/full 视图、精确标签过滤、相对证据门槛与索引缓存失效。"""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="unified-search-v3-"))
        ms.ensure_layout(self.root)
        ms._RETRIEVAL_DOC_CACHE.clear()
        ms._RETRIEVAL_ROOT_CACHE.clear()
        ms._RETRIEVAL_TARGET_CACHE.clear()
        self.handler = ms.TOOL_HANDLERS["search_memory"]

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_brief_is_default_and_minimal_while_full_keeps_metadata(self) -> None:
        MemorySearchTests.add_memory(
            self,
            "id-brief",
            "记忆系统安装位置",
            "记忆系统安装在 D 盘。",
            "完整路径是 D:\\dsh-memory-system，配置在数据目录中。",
            tags=["记忆系统"],
        )
        ms.archive_write(
            self.root,
            {
                "title": "记忆系统备份策略",
                "domain": "computer-science",
                "subdomain": "tooling",
                "content": "记忆系统改动前先备份，备份目录放在 backups 下。",
                "tags": ["记忆系统", "备份"],
            },
        )
        brief = self.handler(self.root, {"query": "记忆系统装在哪里"})
        self.assertEqual(brief["detail"], "brief")
        self.assertEqual(brief["limit"], 5)
        self.assertEqual({hit["source"] for hit in brief["results"]}, {"long-term", "archive"})
        for hit in brief["results"]:
            expected = {"id", "source", "title", "snippet", "cross_score"}
            if hit["source"] == "archive":
                expected.add("path")
            self.assertEqual(set(hit), expected)
        self.assertNotIn("tags", brief["results"][0])

        full = self.handler(self.root, {"query": "记忆系统装在哪里", "detail": "full", "limit": 8})
        self.assertEqual(full["detail"], "full")
        self.assertEqual({hit["source"] for hit in full["results"]}, {"long-term", "archive"})
        for hit in full["results"]:
            self.assertIn("matched_terms", hit)
            self.assertIn("tags", hit)
            self.assertIn("coverage", hit)
        with self.assertRaises(ms.ToolFailure):
            self.handler(self.root, {"query": "记忆系统", "detail": "bogus"})

    def test_tag_filter_is_exact_case_insensitive_across_layers(self) -> None:
        MemorySearchTests.add_memory(
            self,
            "id-ospf",
            "OSPF 邻居排障步骤",
            "OSPF 邻居卡在 ExStart 的排查方法。",
            "检查两边 MTU 与网络类型。",
            tags=["Networking"],
        )
        ms.archive_write(
            self.root,
            {
                "title": "OSPF 邻居状态笔记",
                "domain": "computer-science",
                "subdomain": "networking",
                "content": "OSPF 邻居状态从 Init 到 Full 的过程。",
                "tags": ["networking", "routing"],
            },
        )
        tagged = self.handler(self.root, {"query": "OSPF 邻居", "tag": "NETWORKING"})
        self.assertEqual({hit["source"] for hit in tagged["results"]}, {"long-term", "archive"})
        self.assertEqual(tagged["counts_by_layer"], {"long-term": 1, "mid-term": 0, "archive": 1})
        # 标签是精确匹配，不做前缀/子串模糊匹配。
        self.assertEqual(self.handler(self.root, {"query": "OSPF 邻居", "tag": "Network"})["returned"], 0)
        self.assertEqual(self.handler(self.root, {"query": "OSPF 邻居", "tag": "不存在"})["returned"], 0)
        archive_only = self.handler(self.root, {"query": "OSPF 邻居", "tag": "ROUTING", "scope": "archive"})
        self.assertEqual([hit["source"] for hit in archive_only["results"]], ["archive"])

    def test_relative_evidence_gate_drops_weak_tail_but_keeps_close_hits(self) -> None:
        MemorySearchTests.add_memory(
            self,
            "id-strong",
            "量子路由协议密钥设计",
            "量子路由协议密钥设计要点与参数。",
            "这里详细说明量子路由协议密钥的设计与实现。",
            tags=["量子", "路由", "协议", "密钥"],
        )
        for number in range(1, 5):
            MemorySearchTests.add_memory(
                self,
                f"id-weak-{number}",
                f"校园日常记录{number}",
                "记录校园生活中的见闻。",
                f"今天散步看到路边的路由协议说明牌，记录第{number}条流水账。",
                tags=["日常"],
            )
        result = self.handler(self.root, {"query": "量子 路由 协议 密钥", "limit": 10})
        self.assertEqual(result["results"][0]["id"], "id-strong")
        self.assertGreater(result["counts_by_layer"]["long-term"], 1)
        self.assertLess(result["count"], result["counts_by_layer"]["long-term"])
        top = result["results"][0]["cross_score"]
        for hit in result["results"]:
            self.assertGreaterEqual(hit["cross_score"], top * 0.5)
        self.assertNotIn("weak_note", result)
        self.assertGreaterEqual(result["count"], 1)

    def test_weak_match_emits_weak_note_and_missing_terms_do_not(self) -> None:
        MemorySearchTests.add_memory(
            self,
            "id-mars",
            "天文观测记录",
            "记录了一次火星观测。",
            "火星观测需要注意天气与望远镜校准。",
        )
        weak = self.handler(self.root, {"query": "火星 烹饪"})
        self.assertGreaterEqual(weak["returned"], 1)
        self.assertIn("weak_note", weak)
        self.assertLess(weak["results"][0]["cross_score"], ms._UNIFIED_WEAK_THRESHOLD)
        empty = self.handler(self.root, {"query": "完全不存在的词汇组合"})
        self.assertEqual(empty["returned"], 0)
        self.assertNotIn("weak_note", empty)
        self.assertIn("hint", empty)

    def test_noise_floor_drops_barely_matching_candidates(self) -> None:
        MemorySearchTests.add_memory(
            self,
            "id-noise-floor",
            "日常随记",
            "一条普通日记。",
            "今天路过看看天气。",
        )
        retrieval = ms._retrieval_module()
        noisy = [
            {
                "key": 0,
                "score": 0.2,
                "coverage": 0.36,
                "matched_in": ["body"],
                "matched_terms": ["天气"],
                "snippet": "今天路过看看天气。",
            }
        ]
        # 统一检索会逐层调用 rank_documents，空层也会被调用；夹具只给有文档的层造命中。
        def rank_with_fixture(docs, query):
            return [dict(noisy[0])] if docs else []

        with patch.object(retrieval, "rank_documents", side_effect=rank_with_fixture):
            dropped = self.handler(self.root, {"query": "今天北京天气怎么样"})
        # cross_score≈0.037 < 0.10：只撞到一个常见词的噪声不应作为证据返回。
        self.assertEqual(dropped["returned"], 0)
        self.assertEqual(dropped["count"], 0)
        self.assertEqual(dropped["results"], [])
        self.assertNotIn("weak_note", dropped)
        self.assertIn("hint", dropped)

        noisy[0]["score"] = 0.8
        with patch.object(retrieval, "rank_documents", side_effect=rank_with_fixture):
            kept = self.handler(self.root, {"query": "今天北京天气怎么样"})
        # cross_score≈0.15 ≥ 0.10 但 < 0.30：保留为线索并明确提示证据弱。
        self.assertEqual(kept["returned"], 1)
        self.assertIn("weak_note", kept)
        self.assertLess(kept["results"][0]["cross_score"], ms._UNIFIED_WEAK_THRESHOLD)

    def test_retrieval_cache_invalidates_on_file_change_and_rejects_outside_path(self) -> None:
        self.assertIs(ms._retrieval_module(), ms._retrieval_module())
        MemorySearchTests.add_memory(
            self,
            "id-cache",
            "索引缓存测试条目",
            "标题只含固定词。",
            "正文最初没有目标词。",
        )
        self.assertEqual(self.handler(self.root, {"query": "企鹅滑板"})["returned"], 0)
        entry_path = self.root / "long-term" / "entries" / "id-cache.md"
        entry_path.write_text(
            entry_path.read_text(encoding="utf-8") + "\n补充正文：企鹅滑板在这里。\n",
            encoding="utf-8",
            newline="\n",
        )
        after = self.handler(self.root, {"query": "企鹅滑板"})
        self.assertGreaterEqual(after["returned"], 1)
        self.assertEqual(after["results"][0]["id"], "id-cache")
        self.assertEqual(ms._RETRIEVAL_TARGET_CACHE[(str(self.root), "long-term/entries/id-cache.md")], entry_path.resolve())

        # 索引行指向根目录之外：即便外部文件含查询词也绝不读取。
        outside = self.root.parent / f"{self.root.name}-outside-cache-probe.md"
        outside.write_text("海豚秋千 海豚秋千 海豚秋千\n", encoding="utf-8", newline="\n")
        try:
            index = self.root / "long-term" / "MEMORY-INDEX.md"
            row = (
                "| id-outside | 根目录外文件条目 | long-term | 隔离 | 索引路径位于目录之外。 | 0.9 | "
                "2026-12-01T10:00:00+08:00 | ../" + outside.name + " |\n"
            )
            index.write_text(index.read_text(encoding="utf-8") + row, encoding="utf-8", newline="\n")
            probe = self.handler(self.root, {"query": "海豚秋千"})
            self.assertEqual(probe["returned"], 0)
            self.assertNotIn("id-outside", [hit["id"] for hit in probe["results"]])
            self.assertIsNone(ms._RETRIEVAL_TARGET_CACHE[(str(self.root), "../" + outside.name)])
        finally:
            outside.unlink(missing_ok=True)


class ArchiveRankingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="archive-ranking-test-"))
        ms.ensure_layout(self.root)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def write_note(self, title: str, content: str, tags: list[str]) -> None:
        ms.archive_write(
            self.root,
            {
                "title": title,
                "domain": "computer-science",
                "subdomain": "tooling",
                "content": content,
                "tags": tags,
            },
        )

    def test_focused_short_note_beats_long_note_repeating_only_one_common_term(self) -> None:
        self.write_note(
            "天文期末答案整理",
            "天文期末共八十五道单选题。天文期末答案和每题一句话解析已整理完毕。",
            ["天文", "期末"],
        )
        self.write_note(
            "学期流水账",
            "期末复习。" * 120 + "每天记录一点，没有别的内容。",
            ["日常"],
        )
        result = ms.archive_search(self.root, {"query": "天文期末"})
        self.assertGreaterEqual(result["count"], 1)
        self.assertEqual(result["results"][0]["title"], "天文期末答案整理")

    def test_natural_language_archive_query_ignores_question_tail(self) -> None:
        self.write_note(
            "路由实验五报告说明",
            "路由实验五报告要求：写成 Word 文档，文件名为学号加姓名。",
            ["路由", "实验报告"],
        )
        self.write_note(
            "实验报告格式要求",
            "实验报告需要写实验目的、实验步骤、实验结果和总结。" * 8,
            ["实验报告"],
        )
        result = ms.archive_search(self.root, {"query": "路由实验报告保存在哪个路径"})
        self.assertGreaterEqual(result["count"], 1)
        self.assertEqual(result["results"][0]["title"], "路由实验五报告说明")


if __name__ == "__main__":
    unittest.main(verbosity=2)
