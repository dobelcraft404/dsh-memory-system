#!/usr/bin/env python3
"""Regression test: archive_write must not leave an orphan note when INDEX append fails."""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import memory_system as ms  # noqa: E402


class ArchiveWriteRollbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="archive-rollback-test-"))
        ms.ensure_layout(self.root)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_orphan_note_is_removed_when_index_append_fails(self) -> None:
        before = ms.read_text(self.root / "archive" / "INDEX.md")
        with mock.patch.object(ms, "_append_index_row", side_effect=OSError("simulated disk full")):
            with self.assertRaises(OSError):
                ms.archive_write(self.root, {"title": "回滚测试", "content": "正文", "domain": "computer-science", "subdomain": "networking"})
        notes = [p for p in (self.root / "archive").rglob("*.md") if p.name != "INDEX.md"]
        self.assertEqual(notes, [])
        self.assertEqual(ms.read_text(self.root / "archive" / "INDEX.md"), before)

    def test_normal_write_still_persists(self) -> None:
        result = ms.archive_write(self.root, {"title": "正常写入", "content": "正文", "domain": "inbox"})
        self.assertTrue(result["ok"])
        self.assertTrue((self.root / result["path"]).exists())
        rows = ms.parse_index_table(ms.read_text(self.root / "archive" / "INDEX.md"), ["id", "title", "domain", "subdomain", "tags", "summary", "path", "created_at", "status"])
        self.assertEqual([r["id"] for r in rows], [result["id"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
