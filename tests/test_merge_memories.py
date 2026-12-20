#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""tools/merge_memories.py 回归测试：只用临时根目录，不接触真实记忆。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DEFAULT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DEFAULT))
sys.path.insert(0, str(ROOT_DEFAULT / "tools"))

import consolidate_memory as cm  # noqa: E402
import merge_memories as mm  # noqa: E402
import memory_names as mn  # noqa: E402


def write_entry(root: Path, eid: str, title: str, statement: str, tags: list[str], confidence: float, updated: str) -> Path:
    meta = {
        "id": eid, "title": title, "domain": "general", "subdomain": "unsorted", "type": "long-term",
        "tags": json.dumps(tags, ensure_ascii=False), "summary": statement, "created_at": updated,
        "updated_at": updated, "status": "active", "confidence": json.dumps(confidence), "ttl_hours": cm.LONG_TERM_TTL_HOURS,
    }
    path = root / "long-term" / "entries" / f"{eid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cm.render_frontmatter(meta) + "\n# " + title + "\n\n" + statement + "\n\n## 来源\n- 原始来源内容不应进入合并陈述\n", encoding="utf-8")
    row = cm.render_index_row({"id": eid, "title": title, "type": "long-term", "tags": ", ".join(tags), "summary": statement, "confidence": f"{confidence:.2f}", "updated_at": updated, "path": f"long-term/entries/{eid}.md"}, cm.INDEX_COLUMNS)
    return path, row


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="merge-test-")) / "root"
        (self.root / ".locks").mkdir(parents=True)
        (self.root / "long-term" / "entries").mkdir(parents=True)
        s1 = "Python 的 pathlib.Path.resolve 在 Windows 上会解析符号链接并返回绝对路径，排查时优先使用它。"
        s2 = "Python 的 pathlib.Path.resolve 在 Windows 上会解析符号链接，并返回绝对路径；排查路径时优先使用它。"
        s3 = "完全无关的另一条记忆：华为路由器静态 NAT 需要接口使能。"
        self.p1, r1 = write_entry(self.root, "20260101-000001-aaaaaa", "pathlib resolve 行为", s1, ["python", "路径"], 0.9, "2026-01-01T10:00:00+08:00")
        self.p2, r2 = write_entry(self.root, "20260102-000001-bbbbbb", "路径 resolve 行为", s2, ["python", "路径"], 0.7, "2026-01-02T10:00:00+08:00")
        self.p3, r3 = write_entry(self.root, "20260103-000001-cccccc", "静态 NAT 接口使能", s3, ["python", "网络"], 0.8, "2026-01-03T10:00:00+08:00")
        (self.root / "long-term" / "MEMORY-INDEX.md").write_text(cm.LONG_TERM_INDEX_HEADER + "\n".join([r1, r2, r3]) + "\n", encoding="utf-8")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.root.parent, ignore_errors=True)

    def test_similarity_ignores_shared_tags(self):
        tags = mm._parse_tags({"tags": '["x", "y"]'})
        a = {"text": "甲" * 40, "tags": tags}
        b = {"text": "乙" * 40, "tags": tags}
        self.assertLess(mm.similarity(a, b), 0.9)

    def test_dry_run_changes_nothing(self):
        report = self.root / "report.json"
        before = self.p1.read_text(encoding="utf-8")
        self.assertEqual(mm.main(["--root", str(self.root), "--report", str(report)]), 0)
        data = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(len(data), 1)
        self.assertEqual({m["id"] for m in data[0]["members"]}, {"20260101-000001-aaaaaa", "20260102-000001-bbbbbb"})
        self.assertEqual(self.p1.read_text(encoding="utf-8"), before)
        self.assertFalse((self.root / "backups").exists())

    def test_apply_creates_new_active_and_marks_every_member(self):
        report = self.root / "report.json"
        old_paths = [self.p1, self.p2, self.p3]
        self.assertEqual(mm.main(["--root", str(self.root), "--apply", "--report", str(report)]), 0)
        new_id = json.loads(report.read_text(encoding="utf-8"))[0]["new_id"]
        self.assertNotIn(new_id, {"20260101-000001-aaaaaa", "20260102-000001-bbbbbb"})
        rows = cm.parse_index_table((self.root / "long-term" / "MEMORY-INDEX.md").read_text(encoding="utf-8"), cm.INDEX_COLUMNS)
        new_row = next(r for r in rows if r["id"] == new_id)
        # v2：文件名是摘要化的人类可读名，不再直接用 id；索引 path 才是定位依据。
        self.assertTrue(Path(new_row["path"]).name.endswith("-" + mn.stable_suffix(new_id) + ".md"))
        new_path = self.root / new_row["path"]
        self.assertTrue(new_path.is_file())
        meta, body = cm.parse_frontmatter(new_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["date"], "2026-01-01")
        self.assertEqual(meta["status"], "active")
        self.assertEqual(meta["type"], "long-term")
        self.assertIn("优先使用它", body)
        self.assertIn("优先使用它", body)
        for path in old_paths[:2]:
            m, _ = cm.parse_frontmatter(path.read_text(encoding="utf-8"))
            self.assertEqual(m["status"], "merged")
            self.assertEqual(m["merged_into"], new_id)
        untouched, _ = cm.parse_frontmatter(self.p3.read_text(encoding="utf-8"))
        self.assertEqual(untouched["status"], "active")
        rows = cm.parse_index_table((self.root / "long-term" / "MEMORY-INDEX.md").read_text(encoding="utf-8"), cm.INDEX_COLUMNS)
        ids = [r["id"] for r in rows]
        self.assertEqual(ids.count(new_id), 1)
        self.assertNotIn("20260101-000001-aaaaaa", ids)
        self.assertNotIn("20260102-000001-bbbbbb", ids)
        self.assertIn("20260103-000001-cccccc", ids)
        backups = list((self.root / "backups" / "merge").glob("*/manifest.json"))
        self.assertEqual(len(backups), 1)
        manifest = json.loads(backups[0].read_text(encoding="utf-8"))
        self.assertEqual(manifest["actions"][0]["new_id"], new_id)
        for rel in manifest["backup_files"]:
            self.assertTrue((backups[0].parent / "files" / rel).is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
