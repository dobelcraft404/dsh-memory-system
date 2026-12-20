#!/usr/bin/env python3
"""Tests for tools/kb_sync.py.  Run: python -X utf8 -m unittest tests.test_kb_sync -v"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import kb_sync  # noqa: E402
import memory_system as ms  # noqa: E402


class KbSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="kb-sync-test-"))
        (self.root / "archive" / "inbox" / "2026-12").mkdir(parents=True)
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

    def test_archive_write_roundtrip_is_byte_stable(self) -> None:
        ms.ensure_layout(self.root)
        ms.archive_write(
            self.root,
            {
                "title": "TCP 拥塞控制",
                "content": "# 慢启动\n\n拥塞窗口按指数增长，遇到丢包后进入快速恢复。",
                "domain": "computer-science",
                "subdomain": "networking",
                "tags": ["计网", "408"],
            },
        )
        before_index = (self.root / "archive" / "INDEX.md").read_bytes()
        note = next(p for p in (self.root / "archive").rglob("*.md") if p.name != "INDEX.md")
        before_note = note.read_bytes()
        state = kb_sync.build_state(self.root)
        self.assertFalse(state["index_changed"])
        self.assertEqual(state["changed_notes"], [])
        self.assertEqual(note.read_bytes(), before_note)
        self.assertEqual((self.root / "archive" / "INDEX.md").read_bytes(), before_index)

    def test_new_obsidian_note_dry_run_then_apply(self) -> None:
        note = self.note(
            "archive/inbox/2026-12/网络层笔记.md",
            "# 网络层\n\nIP 负责寻址，路由器按最长前缀匹配转发分组。\n",
        )
        state = kb_sync.build_state(self.root)
        self.assertTrue(state["index_changed"])
        self.assertEqual([n["rel"] for n in state["changed_notes"]], ["archive/inbox/2026-12/网络层笔记.md"])
        self.assertEqual(note.read_text(encoding="utf-8").startswith("# 网络层"), True)  # dry-run untouched
        self.assertFalse((self.root / "state" / "kb_index_manifest.json").exists())

        result = self.apply()
        self.assertIsNotNone(result["backup"]["backup_dir"])
        self.assertTrue(Path(result["backup"]["backup_dir"]).is_dir())
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["id"].startswith("kb-"))
        self.assertEqual(row["title"], "网络层")
        self.assertEqual((row["domain"], row["subdomain"]), ("inbox", "unsorted"))
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["path"], "archive/inbox/2026-12/网络层笔记.md")
        self.assertIn("IP 负责寻址", row["summary"])
        text = note.read_text(encoding="utf-8")
        self.assertIn('title: "网络层"', text)
        self.assertIn("tags: []", text)
        self.assertTrue(text.endswith("# 网络层\n\nIP 负责寻址，路由器按最长前缀匹配转发分组。\n"))
        manifest = json.loads((self.root / "state" / "kb_index_manifest.json").read_text(encoding="utf-8"))
        self.assertIn(row["id"], manifest["notes"])
        self.assertTrue(manifest["notes"][row["id"]]["summary_auto"])
        self.assertFalse(kb_sync.build_state(self.root)["index_changed"])
        self.assertEqual(kb_sync.build_state(self.root)["changed_notes"], [])

    def test_obsidian_block_list_and_unknown_properties_preserved(self) -> None:
        self.note("archive/inbox/2026-12/草稿.md", "# 草稿\n\n正文保持原样。\n")
        self.apply()
        note = next((self.root / "archive").rglob("草稿.md"))
        note.write_text(
            "---\n"
            "aliases:\n"
            "  - 网络层草稿\n"
            "cssclasses: [wide]\n"
            "tags:\n"
            "  - computer-network\n"
            "  - '#408'\n"
            "title: 网络层（Obsidian 改名）\n"
            "domain: computer-science\n"
            "subdomain: networking\n"
            f"id: {self.rows()[0]['id']}\n"
            "---\n\n# 草稿\n\n正文保持原样。\n",
            encoding="utf-8",
            newline="\n",
        )
        state = kb_sync.build_state(self.root)
        self.assertEqual(len(state["changed_notes"]), 1)
        self.apply()
        row = self.rows()[0]
        self.assertEqual(row["title"], "网络层（Obsidian 改名）")
        self.assertEqual((row["domain"], row["subdomain"]), ("computer-science", "networking"))
        self.assertEqual(row["tags"], "computer-network,408")
        text = note.read_text(encoding="utf-8")
        self.assertIn("aliases:\n  - 网络层草稿\n", text)
        self.assertIn("cssclasses: [wide]\n", text)
        self.assertIn('tags: ["computer-network", "408"]', text)
        self.assertIn("\n---\n\n# 草稿\n\n正文保持原样。\n", text)
        # canonical tags must not oscillate on the next run
        again = kb_sync.build_state(self.root)
        self.assertEqual(again["changed_notes"], [])
        self.assertFalse(again["index_changed"])

    def test_body_edit_refreshes_auto_summary_and_fulltext_search(self) -> None:
        self.note("archive/inbox/2026-12/路由.md", "# 路由\n\n基础内容。\n")
        self.apply()
        note = next((self.root / "archive").rglob("路由.md"))
        text = note.read_text(encoding="utf-8")
        padding = "填充说明。" * 30
        text = text.replace("基础内容。", "基础内容。关键术语：BGP 路由反射器。" + padding)
        note.write_text(text, encoding="utf-8", newline="\n")
        state = kb_sync.build_state(self.root)
        self.assertEqual(len(state["changed_notes"]), 1)
        self.apply()
        row = self.rows()[0]
        self.assertIn("关键术语", row["summary"])
        hits = kb_sync.fulltext_search(self.root, "路由反射器", 5)
        self.assertEqual(len(hits), 1)
        self.assertIn("BGP", hits[0]["snippet"])
        self.assertIn("路由反射器", hits[0]["matched_terms"])

    def test_user_summary_is_not_overwritten_on_body_edit(self) -> None:
        self.note("archive/inbox/2026-12/手写摘要.md", "# 手写摘要\n\n第一版。\n")
        self.apply()
        note = next((self.root / "archive").rglob("手写摘要.md"))
        first_summary = self.rows()[0]["summary"]
        text = note.read_text(encoding="utf-8").replace(
            f'summary: "{first_summary}"', 'summary: "我自己的摘要"'
        )
        self.assertIn("我自己的摘要", text)
        note.write_text(text, encoding="utf-8", newline="\n")
        self.apply()
        self.assertEqual(self.rows()[0]["summary"], "我自己的摘要")
        text = note.read_text(encoding="utf-8").replace("第一版。", "第二版内容。")
        note.write_text(text, encoding="utf-8", newline="\n")
        self.apply()
        self.assertEqual(self.rows()[0]["summary"], "我自己的摘要")
        manifest = json.loads((self.root / "state" / "kb_index_manifest.json").read_text(encoding="utf-8"))
        self.assertFalse(next(iter(manifest["notes"].values()))["summary_auto"])

    def test_rename_keeps_id_then_delete_removes_row(self) -> None:
        self.note("archive/inbox/2026-12/旧名字.md", "# 改名测试\n\n主体内容不变。\n")
        self.apply()
        old = self.rows()[0]
        src = next((self.root / "archive").rglob("旧名字.md"))
        dst = src.with_name("新名字.md")
        src.rename(dst)
        state = kb_sync.build_state(self.root)
        self.assertEqual(state["summary"]["rows_added"], 0)
        self.assertEqual(state["summary"]["rows_removed"], 0)
        self.assertEqual(state["summary"]["paths_changed"], [old["id"]])
        self.apply()
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], old["id"])
        self.assertEqual(rows[0]["path"], "archive/inbox/2026-12/新名字.md")
        dst.unlink()
        state = kb_sync.build_state(self.root)
        self.assertEqual(state["summary"]["rows_removed"], 1)
        self.assertEqual(state["summary"]["notes"], 0)
        self.apply()
        self.assertEqual(self.rows(), [])
        self.assertEqual(ms.read_text(self.root / "archive" / "INDEX.md"), ms.ARCHIVE_INDEX_HEADER)

    def test_duplicate_id_aborts_without_writing(self) -> None:
        self.note("archive/inbox/2026-12/a.md", "---\nid: dup-1\ntitle: A\n---\n\n正文 A\n")
        self.note("archive/inbox/2026-12/b.md", "---\nid: dup-1\ntitle: B\n---\n\n正文 B\n")
        before = (self.root / "archive" / "INDEX.md").read_bytes()
        with self.assertRaises(kb_sync.SyncError):
            kb_sync.build_state(self.root)
        self.assertEqual((self.root / "archive" / "INDEX.md").read_bytes(), before)
        self.assertEqual(len(self.rows()), 0)

    def test_non_utf8_note_is_reported_not_destroyed(self) -> None:
        bad = self.root / "archive" / "inbox" / "2026-12" / "gbk.md"
        raw = "# 标题\n\n中文 GBK 编码内容\n".encode("gbk")
        bad.write_bytes(raw)
        with self.assertRaises(kb_sync.SyncError):
            kb_sync.build_state(self.root)
        self.assertEqual(bad.read_bytes(), raw)
        self.assertEqual(self.rows(), [])

    def test_check_mode_exit_codes(self) -> None:
        self.note("archive/inbox/2026-12/检查.md", "# 检查\n\n内容。\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = kb_sync.main(["--root", str(self.root), "--check"])
        self.assertEqual(code, 1)
        self.apply()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = kb_sync.main(["--root", str(self.root), "--check"])
        self.assertEqual(code, 0)

    def test_backup_contains_original_note_and_index(self) -> None:
        self.note("archive/inbox/2026-12/备份.md", "# 备份\n\n内容。\n")
        self.apply()
        note = next((self.root / "archive").rglob("备份.md"))
        old_text = note.read_text(encoding="utf-8")
        modified_text = old_text + "\n追加一行。\n"
        note.write_text(modified_text, encoding="utf-8", newline="\n")
        result = self.apply()
        backup = Path(result["backup"]["backup_dir"])
        # The backup is the pre-sync state, including the not-yet-synced user edit.
        self.assertEqual(
            (backup / "notes" / "archive/inbox/2026-12/备份.md").read_text(encoding="utf-8"), modified_text
        )
        self.assertTrue((backup / "INDEX.md").exists())
        self.assertTrue((backup / "manifest.json").exists())

    def test_mcp_archive_search_falls_back_to_note_body(self) -> None:
        self.note(
            "archive/inbox/2026-12/校园网环境记录.md",
            "# 校园网环境记录\n\n办公区有线口是千兆，夜间十一点后断网，这是之前确认过的结论。\n",
        )
        self.apply()
        # The whole natural-language sentence is not in the INDEX summary.
        result = ms.archive_search(self.root, {"query": "以前确认过的校园网环境怎么样"})
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["count"], 1)
        top = result["results"][0]
        self.assertEqual(top["path"], "archive/inbox/2026-12/校园网环境记录.md")
        self.assertEqual(top.get("matched_in"), "body")
        self.assertIn("千兆", top.get("snippet", ""))
        # Legacy index-only queries keep working.
        legacy = ms.archive_search(self.root, {"query": "校园网环境记录"})
        self.assertEqual(legacy["results"][0]["title"], "校园网环境记录")


if __name__ == "__main__":
    unittest.main(verbosity=2)
