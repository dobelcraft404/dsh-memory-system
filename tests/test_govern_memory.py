#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""tools/govern_memory.py 回归测试：只用临时根目录，不接触真实记忆。"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DEFAULT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DEFAULT))
sys.path.insert(0, str(ROOT_DEFAULT / "tools"))

import consolidate_memory as cm  # noqa: E402
import govern_memory as gm  # noqa: E402


class GovernTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="govern-test-"))
        self.root = self.tmp / "root"
        (self.root / ".locks").mkdir(parents=True)
        (self.root / "long-term" / "entries").mkdir(parents=True)
        (self.root / "mid-term").mkdir(parents=True)
        (self.root / "short-term").mkdir(parents=True)
        (self.root / "state").mkdir(parents=True)
        self.rows = []
        self.paths = {}
        data = [("a", 0.90, "2026-01-05"), ("b", 0.30, "2026-01-01"), ("c", 0.50, "2026-01-03"), ("d", 0.70, "2026-01-04"), ("e", 0.40, "2026-01-02")]
        for suffix, conf, date in data:
            eid = f"20260101-00000{suffix}-{suffix*6}"
            title = f"记忆条目 {suffix}"
            meta = {"id": eid, "title": title, "domain": "general", "subdomain": "unsorted", "type": "long-term", "tags": '["test"]', "summary": title, "confidence": json.dumps(conf), "created_at": date + "T10:00:00+08:00", "updated_at": date + "T10:00:00+08:00", "status": "active", "ttl_hours": cm.LONG_TERM_TTL_HOURS}
            p = self.root / "long-term" / "entries" / f"{eid}.md"
            p.write_text(cm.render_frontmatter(meta) + f"\n# {title}\n\n正文 {suffix}\n", encoding="utf-8")
            self.paths[eid] = p
            self.rows.append(cm.render_index_row({"id": eid, "title": title, "type": "long-term", "tags": "test", "summary": title, "confidence": f"{conf:.2f}", "updated_at": date + "T10:00:00+08:00", "path": f"long-term/entries/{eid}.md"}, cm.INDEX_COLUMNS))
        (self.root / "long-term" / "MEMORY-INDEX.md").write_text(cm.LONG_TERM_INDEX_HEADER + "\n".join(self.rows) + "\n", encoding="utf-8")
        (self.root / "mid-term" / "MEMORY-INDEX.md").write_text(cm.MID_TERM_INDEX_HEADER, encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rows(self, layer):
        return cm.parse_index_table((self.root / layer / "MEMORY-INDEX.md").read_text(encoding="utf-8"), cm.INDEX_COLUMNS)

    def test_rebalance_dry_run_apply_and_restore(self):
        before = {eid: p.read_bytes() for eid, p in self.paths.items()}
        long_before = (self.root / "long-term" / "MEMORY-INDEX.md").read_bytes()
        mid_before = (self.root / "mid-term" / "MEMORY-INDEX.md").read_bytes()
        self.assertEqual(gm.main(["--root", str(self.root), "rebalance", "--max-long-term", "3"]), 0)
        self.assertEqual(len(self._rows("long-term")), 5)
        self.assertEqual(len(self._rows("mid-term")), 0)
        self.assertEqual(gm.main(["--root", str(self.root), "rebalance", "--max-long-term", "3", "--apply"]), 0)
        long_rows = self._rows("long-term")
        mid_rows = self._rows("mid-term")
        self.assertEqual(len(long_rows), 3)
        self.assertEqual(len(mid_rows), 2)
        demoted = {r["id"] for r in mid_rows}
        self.assertEqual(demoted, set(self.paths) - {r["id"] for r in long_rows})
        # 最低置信度 .30 与 .40 被选中；id 末段分别是 b、e。
        self.assertTrue(all(k.endswith(("-b", "-e")) or "00000b" in k or "00000e" in k for k in demoted))
        for r in mid_rows:
            self.assertEqual(r["type"], "mid-term")
            meta, _ = cm.parse_frontmatter(self.paths[r["id"]].read_text(encoding="utf-8"))
            self.assertEqual(meta["status"], "mid-term")
            self.assertEqual(meta["type"], "mid-term")
            self.assertEqual(meta["demotion_reason"], "capacity")
            self.assertAlmostEqual(float(meta["confidence"]), 0.30 if "00000b" in r["id"] else 0.40, places=4)
            self.assertEqual(r["confidence"], "0.30" if "00000b" in r["id"] else "0.40")
            self.assertTrue((self.root / r["path"]).is_file())
        backups = list((self.root / "backups" / "governance").glob("*-rebalance/manifest.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(gm.main(["--root", str(self.root), "restore", "--backup-dir", str(backups[0].parent), "--apply"]), 0)
        for eid, p in self.paths.items():
            self.assertEqual(p.read_bytes(), before[eid])
        self.assertEqual((self.root / "long-term" / "MEMORY-INDEX.md").read_bytes(), long_before)
        self.assertEqual((self.root / "mid-term" / "MEMORY-INDEX.md").read_bytes(), mid_before)

    def test_quarantine_only_moves_residue_and_restores(self):
        junk_dir = self.root / ".tmp-consolidate-test"
        (junk_dir / "sub").mkdir(parents=True)
        (junk_dir / "sub" / "junk.txt").write_text("junk", encoding="utf-8")
        stale_bak = self.root / "old.py.bak-20260101"
        stale_bak.write_text("old", encoding="utf-8")
        (self.root / "tests" / "tmp-e2e").mkdir(parents=True)
        (self.root / "tests" / "tmp-e2e" / "out.txt").write_text("e2e", encoding="utf-8")
        live = self.root / "state" / "producer_state.json"
        live.write_text('{"version":2}', encoding="utf-8")
        active = self.root / "README.md"
        active.write_text("keep", encoding="utf-8")
        qroot = self.tmp / "quarantine"
        self.assertEqual(gm.main(["--root", str(self.root), "quarantine", "--quarantine-root", str(qroot)]), 0)
        self.assertTrue(junk_dir.exists())
        self.assertEqual(gm.main(["--root", str(self.root), "quarantine", "--quarantine-root", str(qroot), "--apply"]), 0)
        for rel in [".tmp-consolidate-test", "old.py.bak-20260101", "tests/tmp-e2e"]:
            self.assertFalse((self.root / rel).exists())
            self.assertTrue((qroot / rel).exists() or any(qroot.glob(f"*/{rel}")))
        self.assertEqual(live.read_text(encoding="utf-8"), '{"version":2}')
        self.assertEqual(active.read_text(encoding="utf-8"), "keep")
        manifests = list((self.root / "backups" / "governance").glob("*-quarantine/manifest.json"))
        self.assertEqual(len(manifests), 1)
        self.assertEqual(gm.main(["--root", str(self.root), "restore", "--backup-dir", str(manifests[0].parent), "--apply"]), 0)
        self.assertEqual((junk_dir / "sub" / "junk.txt").read_text(encoding="utf-8"), "junk")
        self.assertTrue(stale_bak.is_file())
        self.assertTrue((self.root / "tests" / "tmp-e2e" / "out.txt").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
