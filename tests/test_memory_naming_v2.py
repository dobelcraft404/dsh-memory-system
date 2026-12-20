#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2 命名、月文件夹摘要索引、归档/长期/短期路径与迁移脚本的回归测试（全部临时目录）。"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import consolidate_memory as cm  # noqa: E402
import kb_sync  # noqa: E402
import memory_names as mn  # noqa: E402
import memory_system as ms  # noqa: E402
import migrate_memory_names as migrate  # noqa: E402
import produce_short_term as pst  # noqa: E402


class MemoryNamesTests(unittest.TestCase):
    def test_archive_filename_uses_title_not_date(self) -> None:
        name = mn.archive_filename("2026-12-01 TCP 拥塞控制（慢启动 + 快恢复）", "kb-20261201-101010-abcdef")
        # kb- 前缀的稳定后缀由 id 哈希派生，与系统 id 实际写入一致。
        self.assertEqual(mn.stable_suffix("kb-20261201-101010-abcdef"), mn.stable_suffix("kb-20261201-101010-abcdef"))
        self.assertTrue(name.endswith(f"-{mn.stable_suffix('kb-20261201-101010-abcdef')}.md"))
        self.assertTrue(name.startswith("TCP-拥塞控制"))
        self.assertNotRegex(name, r"^\d{4}-\d{2}-\d{2}")
        self.assertEqual(mn.date_part("2026-12-01T10:10:10+08:00"), "2026-12-01")

    def test_long_term_filename_prefers_summary_and_stable_suffix(self) -> None:
        name = mn.entry_filename("20261201-101010-abc123", "标题", "第一句是摘要。第二句不该进文件名。")
        self.assertEqual(name, "第一句是摘要-abc123.md")
        self.assertLessEqual(len(name), mn.MAX_FILENAME_CHARS + 3)
        a = mn.entry_filename("producer-" + "a" * 64, "同一标题", "同一标题")
        b = mn.entry_filename("producer-" + "b" * 64, "同一标题", "同一标题")
        self.assertNotEqual(a, b)
        self.assertEqual(a, mn.entry_filename("producer-" + "a" * 64, "改标题但摘要优先？", "同一标题"))
        self.assertNotIn("producer-", a)

    def test_unsafe_characters_removed_and_condense_short(self) -> None:
        name = mn.make_filename('CON', "id-123456")
        self.assertEqual(name, "记忆-CON-123456.md")
        name2 = mn.make_filename("a/b:c*d?e\"f<g>h|i", "kb-x")
        self.assertNotRegex(name2, r'[\\/:*?"<>|]')
        self.assertLessEqual(len(mn.condense_summary("背景：" + "很长的内容" * 30, limit=20)), 20)


class KbFolderIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="kb-folder-index-"))
        for month in ("2026-11", "2026-12"):
            (self.root / "archive" / "inbox" / month).mkdir(parents=True)
        (self.root / "archive" / "INDEX.md").write_text(ms.ARCHIVE_INDEX_HEADER, encoding="utf-8", newline="\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def note(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def apply(self) -> dict:
        with contextlib.ExitStack() as stack:
            stack.enter_context(ms.file_lock(self.root / ".locks" / "kb_sync.lock"))
            stack.enter_context(ms.file_lock(self.root / ".locks" / "archive.lock"))
            state = kb_sync.build_state(self.root)
            backup = kb_sync.apply_state(state)
        return {"state": state, "backup": backup}

    def rows(self) -> list[dict[str, str]]:
        return ms.parse_index_table(ms.read_text(self.root / "archive" / "INDEX.md"), kb_sync.COLUMNS)

    def test_month_index_is_summary_of_summaries_and_not_a_note(self) -> None:
        self.note("archive/inbox/2026-12/路由.md", "# 路由\n\n路由器按最长前缀匹配转发分组。\n")
        self.note("archive/inbox/2026-12/交换.md", "# 交换\n\n交换机基于 MAC 地址表在工作链路层转发帧。\n")
        self.note("archive/inbox/2026-11/旧笔记.md", "# 旧笔记\n\n十一月的内容。\n")
        state = kb_sync.build_state(self.root)
        self.assertTrue(state["folder_indexes_changed"])
        self.assertEqual(len(state["folder_indexes"]), 2)
        # dry-run 不落盘
        month_index = self.root / "archive" / "inbox" / "2026-12" / "INDEX.md"
        self.assertFalse(month_index.exists())
        self.apply()
        self.assertTrue(month_index.is_file())
        text = month_index.read_text(encoding="utf-8")
        self.assertIn("# 2026-12 · inbox 记忆索引", text)
        self.assertIn("摘要的摘要", text)
        full_rows = {r["path"]: r for r in self.rows()}
        dec_rows = [r for p, r in full_rows.items() if "/2026-12/" in p]
        self.assertEqual(len(dec_rows), 2)
        # 月索引每条 = 该记忆的 id/title/微摘要/日期/相对月文件夹的路径；摘要比全量摘要短或相等。
        for row in dec_rows:
            compact = mn.condense_summary(row["summary"])
            self.assertIn(row["id"], text)
            self.assertIn(row["title"][:20], text)
            self.assertIn(compact, text)
            self.assertIn(Path(row["path"]).stem, text)
        self.assertNotIn(full_rows["archive/inbox/2026-11/旧笔记.md"]["id"], text)
        self.assertEqual(len(self.rows()), 3)  # 月索引绝不进入根 INDEX
        again = kb_sync.build_state(self.root)
        self.assertEqual(again["folder_indexes_changed"], [])
        self.assertEqual(again["folder_indexes_removed"], [])
        self.assertEqual(again["changed_notes"], [])
        self.assertFalse(again["index_changed"])

    def test_user_edits_refresh_month_index_manifest_and_backup(self) -> None:
        note = self.note("archive/inbox/2026-12/路由.md", "# 路由\n\n第一版正文，说明静态路由。\n")
        self.apply()
        first = self.rows()[0]
        month_index = self.root / "archive" / "inbox" / "2026-12" / "INDEX.md"
        old_month_text = month_index.read_text(encoding="utf-8")
        self.assertIn("静态路由", old_month_text)
        note.write_text(note.read_text(encoding="utf-8").replace("第一版正文，说明静态路由。", "第二版正文：OSPF 是链路状态路由协议，使用 Dijkstra 计算最短路径。"), encoding="utf-8", newline="\n")
        self.apply()
        new_month_text = month_index.read_text(encoding="utf-8")
        self.assertNotEqual(new_month_text, old_month_text)
        self.assertIn("OSPF", new_month_text)
        self.assertNotIn("静态路由", new_month_text)
        self.assertIn(first["id"], new_month_text)
        manifest = json.loads((self.root / "state" / "kb_index_manifest.json").read_text(encoding="utf-8"))
        self.assertIn(first["id"], manifest["notes"])
        backups = list((self.root / "backups" / "kb_sync").glob("*/folder_indexes/archive/inbox/2026-12/INDEX.md"))
        self.assertTrue(backups)
        self.assertEqual(backups[-1].read_text(encoding="utf-8"), old_month_text)

    def test_month_index_removed_when_last_note_leaves(self) -> None:
        note = self.note("archive/inbox/2026-12/唯一.md", "# 唯一\n\n只有这一条。\n")
        self.apply()
        month_index = self.root / "archive" / "inbox" / "2026-12" / "INDEX.md"
        self.assertTrue(month_index.is_file())
        note.unlink()
        state = kb_sync.build_state(self.root)
        self.assertEqual(state["folder_indexes_removed"], ["archive/inbox/2026-12/INDEX.md"])
        self.apply()
        self.assertFalse(month_index.exists())
        self.assertEqual(self.rows(), [])
        again = kb_sync.build_state(self.root)
        self.assertEqual(again["folder_indexes_removed"], [])
        self.assertEqual(again["folder_indexes_changed"], [])

    def test_archive_write_filename_and_date(self) -> None:
        ms.ensure_layout(self.root)
        result = ms.archive_write(
            self.root,
            {
                "title": "路由反射器与 BGP 选路规则",
                "content": "# 路由反射器\n\nRR 通过反射 iBGP 路由减少全互联需求。",
                "domain": "computer-science",
                "subdomain": "networking",
                "tags": ["BGP"],
            },
        )
        note = next(p for p in (self.root / "archive").rglob("*.md") if p.name != "INDEX.md")
        note_id = ms.parse_frontmatter(note.read_text(encoding="utf-8"))[0]["id"]
        self.assertEqual(note.name, mn.archive_filename("路由反射器与 BGP 选路规则", note_id))
        self.assertFalse(note.name.startswith("2026-"))
        meta, _ = ms.parse_frontmatter(note.read_text(encoding="utf-8"))
        self.assertRegex(meta["date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(meta["date"], mn.date_part(meta["created_at"]))
        state = kb_sync.build_state(self.root)
        self.assertEqual(state["changed_notes"], [])
        self.assertFalse(state["index_changed"])
        self.assertEqual(state["folder_indexes_changed"], [])
        self.assertTrue(result)


class LongShortNamingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="memory-names-write-"))
        ms.ensure_layout(self.root)
        (self.root / "short-term").mkdir(exist_ok=True)
        (self.root / "long-term" / "entries").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_produce_short_term_writes_summary_filename_and_fixed_date(self) -> None:
        memory = {"statement": "用户要求所有记忆文件名使用可读摘要。", "title": "命名偏好", "tags": ["记忆"], "importance": 0.8}
        path = pst.write_entry(self.root, "session-x", memory, 1)
        self.assertEqual(path.name, mn.entry_filename("producer-" + pst.sha256_text(pst.normalize_statement(memory["statement"])), "命名偏好", memory["statement"]))
        meta, body = ms.parse_frontmatter(path.read_text(encoding="utf-8"))
        self.assertEqual(meta["type"], "short-term")
        self.assertRegex(meta["date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(meta["summary"], memory["statement"])
        self.assertEqual(meta["status"], "active")
        text = path.read_text(encoding="utf-8")
        self.assertLess(text.index("date:"), text.index("created_at:"))
        # 同一陈述重放写入同一路径（不新增文件）
        path2 = pst.write_entry(self.root, "session-x", memory, 2)
        self.assertEqual(path, path2)
        self.assertEqual(len(list((self.root / "short-term").glob("*.md"))), 1)

    def test_promote_long_term_has_readable_name_and_date_before_created_at(self) -> None:
        candidate = cm.Candidate(text="用户偏好所有记忆文件以摘要命名。", confidence=0.9, tags=["命名"], source="short-term/old.md")
        existing: set[str] = set()
        entries: list = []
        now = datetime(2026, 12, 19, 17, 0, 0).astimezone()
        rel = cm.promote_candidate(self.root, candidate, now, existing, False, entries)
        path = self.root / rel
        self.assertTrue(path.is_file())
        self.assertNotRegex(path.name, r"^\d{8}-")
        meta, _ = ms.parse_frontmatter(path.read_text(encoding="utf-8"))
        self.assertEqual(meta["date"], "2026-12-19")
        text = path.read_text(encoding="utf-8")
        self.assertLess(text.index("type:"), text.index("date:"))
        self.assertLess(text.index("date:"), text.index("created_at:"))
        self.assertEqual(len(list((self.root / "long-term" / "entries").glob("*.md"))), 1)
        rows = ms.parse_index_table((self.root / "long-term" / "MEMORY-INDEX.md").read_text(encoding="utf-8"), cm.INDEX_COLUMNS)
        self.assertEqual(rows[-1]["path"], rel)


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="memory-names-migrate-"))
        old_month = self.root / "archive" / "inbox" / "2026-11"
        old_month.mkdir(parents=True)
        self.archive_old = old_month / "2026-11-20_旧归档笔记：日期前缀.md"
        self.archive_old.write_text(
            '---\nid: "20261120-101010-aa11bb"\ntitle: "旧归档笔记：日期前缀"\ndomain: "inbox"\nsubdomain: "unsorted"\ntags: ["旧"]\nsummary: "旧摘要。"\ncreated_at: "2026-11-20T10:10:10+08:00"\nstatus: "active"\n---\n\n# 旧归档笔记\n\n正文保持。\n',
            encoding="utf-8", newline="\n",
        )
        (self.root / "archive" / "INDEX.md").write_text(ms.ARCHIVE_INDEX_HEADER + "| 20261120-101010-aa11bb | 旧归档笔记 | inbox | unsorted | 旧 | 旧摘要。 | 2026-11-20 | active | archive/inbox/2026-11/2026-11-20_旧归档笔记：日期前缀.md |\n", encoding="utf-8", newline="\n")
        (self.root / "long-term" / "entries").mkdir(parents=True)
        (self.root / "short-term").mkdir()
        self.short_producer = self.root / "short-term" / ("producer-" + "a" * 64 + ".md")
        self.short_producer.write_text('---\nid: "producer-' + "a" * 64 + '"\ntitle: "动手前先核查"\ncreated_at: "2026-11-20T19:35:53+08:00"\nupdated_at: "2026-11-20T19:35:53+08:00"\nsource: "session:session-x"\ntags: ["习惯", "流程"]\nimportance: 0.8\nproducer: "produce_short_term.py"\n---\n\n# 动手前先核查\n\n小林要求动手前先核查历史约定。\n', encoding="utf-8", newline="\n")
        self.short_legacy = self.root / "short-term" / "2026-11-05_124656_19eded18_01.md"
        self.short_legacy.write_text('---\nid: "20261105-124656-336594"\ntitle: "DSHL 运行环境与工作区"\ncreated_at: "2026-11-05T12:46:56+08:00"\nupdated_at: "2026-11-05T12:46:56+08:00"\nsource: "session:session-y"\ntags: ["环境"]\nimportance: 0.7\nproducer: "produce_short_term.py"\n---\n\n# DSHL 运行环境与工作区\n\n工作目录为 E:\\workspace。\n', encoding="utf-8", newline="\n")
        (self.root / "short-term" / "README.md").write_text("# README\n\n说明文件。\n", encoding="utf-8", newline="\n")
        self.long_old = self.root / "long-term" / "entries" / "20261120-190000-cc22dd.md"
        self.long_old.write_text('---\nid: "20261120-190000-cc22dd"\ntitle: "旧长期记忆"\ndomain: "general"\nsubdomain: "uncategorized"\ntype: "long-term"\ntags: ["约定"]\nsummary: "旧长期记忆摘要。补充说明。"\ncreated_at: "2026-11-20T19:00:00+08:00"\nupdated_at: "2026-11-20T19:00:00+08:00"\nstatus: "active"\nconfidence: 0.9\nsources: ["short-term/producer-' + "a" * 64 + '.md"]\nttl_hours: 720\n---\n\n# 旧长期记忆\n\n旧长期记忆摘要。补充说明。\n\n## 来源\n- short-term/producer-' + "a" * 64 + '.md\n', encoding="utf-8", newline="\n")
        (self.root / "long-term" / "MEMORY-INDEX.md").write_text(cm.LONG_TERM_INDEX_HEADER + '| 20261120-190000-cc22dd | 旧长期记忆 | long-term | 约定 | 旧长期记忆摘要。补充说明。 | 0.90 | 2026-11-20T19:00:00+08:00 | long-term/entries/20261120-190000-cc22dd.md |\n', encoding="utf-8", newline="\n")
        (self.root / "mid-term").mkdir()
        (self.root / "mid-term" / "MEMORY-INDEX.md").write_text(cm.MID_TERM_INDEX_HEADER + "\n", encoding="utf-8", newline="\n")
        (self.root / "SUGGESTIONS.md").write_text("# 建议\n\n- 来源：short-term/producer-" + "a" * 64 + ".md | 待确认\n- 来源：short-term/2026-11-05_124656_19eded18_01.md | 旧\n", encoding="utf-8", newline="\n")
        (self.root / "state").mkdir()
        cache = self.root / "state" / "session-cache"
        cache.mkdir()
        (cache / "x.json").write_text(json.dumps({"source": "short-term/2026-11-05_124656_19eded18_01.md"}, ensure_ascii=False), encoding="utf-8", newline="\n")
        self.originals = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file() and p.name != "README.md"}

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def run_cli(self, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = migrate.main(["--root", str(self.root), *extra])
        return code, out.getvalue()

    def test_preview_does_not_write_anything(self) -> None:
        code, out = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("[preview] notes=4 renamed=4 ref_files_to_update=4", out)
        for path, data in self.originals.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertFalse((self.root / "backups").exists())

    def test_apply_renames_updates_refs_is_idempotent_and_rolls_back(self) -> None:
        code, out = self.run_cli("--apply", "--json")
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual((payload["renamed"], payload["written"], payload["ref_files_to_update"]), (4, 4, 4))
        backup = Path(payload["backup_dir"])
        self.assertTrue((backup / "manifest.json").is_file())
        for old in (self.archive_old, self.short_producer, self.short_legacy, self.long_old):
            self.assertFalse(old.exists())
        archive_new = next((self.root / "archive" / "inbox" / "2026-11").glob("旧归档笔记*.md"))
        self.assertEqual(archive_new.name, "旧归档笔记-日期前缀-aa11bb.md")
        self.assertEqual(sorted(p.name for p in (self.root / "short-term").glob("*.md")), sorted(["README.md", mn.entry_filename("producer-" + "a" * 64, "动手前先核查", "小林要求动手前先核查历史约定。"), mn.entry_filename("20261105-124656-336594", "DSHL 运行环境与工作区", "工作目录为 E:\\workspace。")]))
        long_new = next((self.root / "long-term" / "entries").glob("*.md"))
        self.assertEqual(long_new.name, mn.entry_filename("20261120-190000-cc22dd", "旧长期记忆", "旧长期记忆摘要。补充说明。"))
        # archive/long 保留正文，只在 created_at 前插入 date。
        atext = archive_new.read_text(encoding="utf-8")
        self.assertLess(atext.index("date:"), atext.index("created_at:"))
        self.assertIn('date: "2026-11-20"', atext)
        self.assertIn("\n---\n\n# 旧归档笔记\n\n正文保持。\n", atext)
        ltext = long_new.read_text(encoding="utf-8")
        self.assertIn('date: "2026-11-20"', ltext)
        self.assertLess(ltext.index("date:"), ltext.index("created_at:"))
        # 长期条目的 sources 与正文引用都改成了新短期路径。
        sp_new = mn.entry_filename("producer-" + "a" * 64, "动手前先核查", "小林要求动手前先核查历史约定。")
        self.assertIn(f"short-term/{sp_new}", ltext)
        self.assertNotIn("short-term/producer-" + "a" * 64, ltext)
        self.assertIn(f"long-term/entries/{long_new.name}", (self.root / "long-term" / "MEMORY-INDEX.md").read_text(encoding="utf-8"))
        self.assertIn(f"archive/inbox/2026-11/{archive_new.name}", (self.root / "archive" / "INDEX.md").read_text(encoding="utf-8"))
        sugg = (self.root / "SUGGESTIONS.md").read_text(encoding="utf-8")
        self.assertIn(f"short-term/{sp_new}", sugg)
        self.assertNotIn("short-term/producer-", sugg)
        cache = json.loads((self.root / "state" / "session-cache" / "x.json").read_text(encoding="utf-8"))
        legacy_name = mn.entry_filename("20261105-124656-336594", "DSHL 运行环境与工作区", "工作目录为 E:\\workspace。")
        self.assertEqual(cache["source"], f"short-term/{legacy_name}")
        # 短期记忆标准化字段与日期。
        spath = self.root / "short-term" / sp_new
        meta, body = ms.parse_frontmatter(spath.read_text(encoding="utf-8"))
        self.assertEqual(meta["type"], "short-term")
        self.assertEqual(meta["date"], "2026-11-20")
        self.assertEqual(meta["summary"], "小林要求动手前先核查历史约定。")
        self.assertEqual(meta["status"], "active")
        self.assertTrue(spath.read_text(encoding="utf-8").endswith("\n\n# 动手前先核查\n\n小林要求动手前先核查历史约定。\n"))
        self.assertEqual(body.strip().splitlines()[0], "# 动手前先核查")
        self.assertEqual((self.root / "short-term" / "README.md").read_text(encoding="utf-8"), "# README\n\n说明文件。\n")

        code2, out2 = self.run_cli("--apply", "--json")
        self.assertEqual(code2, 0, out2)
        payload2 = json.loads(out2)
        self.assertEqual((payload2["renamed"], payload2["written"], payload2["ref_files_to_update"], payload2["backup_dir"]), (0, 0, 0, None))

        code3, out3 = self.run_cli("--rollback", str(backup), "--json")
        self.assertEqual(code3, 0, out3)
        for old, data in self.originals.items():
            self.assertEqual(old.read_bytes(), data, f"rollback mismatch: {old}")
        self.assertFalse(archive_new.exists())
        self.assertFalse(long_new.exists())
        self.assertFalse(spath.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
