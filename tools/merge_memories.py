#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""merge_memories.py —— 保守合并长期记忆里的近似重复条目。

做法：读 long-term 索引对应的 active 条目 → 共享 token/标签分块 → 对候选对只按
标题+陈述的 SequenceMatcher 相似度（不再用共享标签抬高下限）聚簇（并查集）→
默认只预览；--apply 时：
  1. 取 consolidate 进程锁，写前把涉事条目与 long-term 索引备份到
     <root>/backups/merge/<stamp>/files/ 并写 manifest.json；
  2. 生成新 id 的合并条目（不覆盖任何原件），正文保留每个成员完整陈述；
  3. 所有成员（含最新那条）标记 status: merged、merged_into: <新id>，文件保留；
  4. 删除所有成员旧索引行，追加新 id 一行。
旧实现会覆盖最新成员再把它标成 merged_into 自己且保留旧索引行，导致产物失活
或索引重复；本版已修复，并补 tests/test_merge_memories.py。
"""

from __future__ import annotations

import argparse
import json
import secrets
import shutil
import sys
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

ROOT_DEFAULT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DEFAULT))

import consolidate_memory as cm  # noqa: E402
import memory_names as mn  # noqa: E402

DEFAULT_THRESHOLD = 0.90


def _parse_tags(meta: dict) -> list[str]:
    tags = meta.get("tags")
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except json.JSONDecodeError:
            tags = [item.strip() for item in tags.strip("[]").split(",") if item.strip()]
    if not isinstance(tags, list):
        tags = []
    return [str(tag) for tag in tags]


def load_entries(root: Path) -> list[dict]:
    """按 long-term 索引取 active 条目，避免把未索引的孤儿文件当作可合并来源。"""
    index = root / "long-term" / "MEMORY-INDEX.md"
    rows = cm.parse_index_table(cm.read_text(index), cm.INDEX_COLUMNS) if index.is_file() else []
    entries: list[dict] = []
    for row in rows:
        eid = str(row.get("id", "")).strip()
        rel = str(row.get("path", "")).strip()
        if not eid or not rel.startswith("long-term/entries/") or not rel.endswith(".md"):
            continue
        path = root / rel
        if not path.is_file():
            continue
        text = cm.read_text(path)
        meta, body = cm.parse_frontmatter(text)
        if not meta:
            continue
        if str(meta.get("status", "active")).strip().lower() != "active":
            continue
        if str(meta.get("type", "long-term")).strip().lower() != "long-term":
            continue
        if str(meta.get("id", "")).strip() not in ("", eid):
            continue
        title = str(meta.get("title", "")).strip()
        # 陈述：正文中 ## 合并记录 / ## 来源 / ## 说明 之前的非标题、非列表段落全文。
        statement_lines: list[str] = []
        for line in body.splitlines():
            stripped = line.strip()
            if stripped.startswith("## ") and stripped[3:].strip() in ("合并记录", "来源", "说明"):
                break
            if not stripped or stripped.startswith("#") or stripped.startswith("- "):
                continue
            statement_lines.append(stripped)
        statement = " ".join(statement_lines).strip() or str(meta.get("summary", "")).strip()
        try:
            confidence = float(meta.get("confidence", row.get("confidence", 0.7)))
        except (TypeError, ValueError):
            confidence = 0.7
        entries.append(
            {
                "id": eid,
                "path": path,
                "meta": meta,
                "title": title,
                "statement": statement,
                "tags": _parse_tags(meta),
                "confidence": confidence,
                "updated_at": str(meta.get("updated_at", row.get("updated_at", ""))),
                "text": cm.normalize_text(f"{title} {statement}"),
            }
        )
    return entries


def similarity(left: dict, right: dict) -> float:
    """只衡量文本相似度；共享标签只是候选线索，不再人为抬高下限。"""
    return SequenceMatcher(None, left["text"], right["text"]).ratio()


def candidate_pairs(entries: list[dict], min_shared: int = 1) -> list[tuple[int, int]]:
    token_index: dict[str, list[int]] = {}
    for index, entry in enumerate(entries):
        tokens = {token for token in entry["text"].split() if len(token) >= 2}
        for tag in entry["tags"]:
            tokens.add("tag:" + tag.casefold())
        for token in tokens:
            token_index.setdefault(token, []).append(index)
    seen: set[tuple[int, int]] = set()
    for indexes in token_index.values():
        if len(indexes) < 2 or len(indexes) > 40:
            continue
        for i in range(len(indexes)):
            for j in range(i + 1, len(indexes)):
                seen.add((indexes[i], indexes[j]))
    return sorted(seen)


def cluster(entries: list[dict], pairs: list[tuple[int, int]], threshold: float) -> list[list[int]]:
    parent = list(range(len(entries)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for left, right in pairs:
        if similarity(entries[left], entries[right]) >= threshold:
            ra, rb = find(left), find(right)
            if ra != rb:
                parent[ra] = rb
    groups: dict[int, list[int]] = {}
    for index in range(len(entries)):
        groups.setdefault(find(index), []).append(index)
    return [members for members in groups.values() if len(members) > 1]


def new_merge_id(root: Path, now: datetime) -> str:
    while True:
        candidate = f"merged-{now.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        entries_dir = root / "long-term" / "entries"
        if not (entries_dir / f"{candidate}.md").exists() and not list(entries_dir.glob(f"*-{candidate[-6:]}.md")):
            return candidate


def build_merged(entries: list[dict], members: list[int], now: datetime, new_id: str) -> dict:
    items = sorted((entries[index] for index in members), key=lambda item: (item["updated_at"], item["id"]))
    newest = items[-1]
    statements: list[str] = []
    for item in items:
        statement = item["statement"].strip()
        if not statement:
            continue
        if not any(SequenceMatcher(None, statement, kept).ratio() >= 0.95 for kept in statements):
            statements.append(statement)
    tags: list[str] = []
    for item in items:
        for tag in item["tags"]:
            if tag and tag not in tags:
                tags.append(tag)
    title = newest["title"] or (statements[0][:24] if statements else "合并记忆")
    summary = str(newest["meta"].get("summary", "")).strip() or (statements[0] if statements else "")
    earliest = min((str(item["meta"].get("created_at", "")).strip() for item in items if str(item["meta"].get("created_at", "")).strip()), default=str(cm.isoformat_seconds(now)))
    meta = {
        "id": new_id,
        "title": title[: cm.MAX_TITLE_CHARS],
        "domain": str(newest["meta"].get("domain", "inbox")),
        "subdomain": str(newest["meta"].get("subdomain", "unsorted")),
        "type": "long-term",
        "date": mn.date_part(earliest) or mn.date_part(cm.isoformat_seconds(now)),
        "tags": json.dumps(tags[: cm.MAX_TAGS], ensure_ascii=False),
        "summary": summary[: cm.MAX_SUMMARY_CHARS],
        "created_at": earliest,
        "updated_at": cm.isoformat_seconds(now),
        "status": "active",
        "confidence": json.dumps(round(max(item["confidence"] for item in items), 4)),
        "sources": json.dumps(sorted({item["id"] for item in items}), ensure_ascii=False),
        "ttl_hours": cm.LONG_TERM_TTL_HOURS,
        "merged_from": json.dumps(sorted(item["id"] for item in items), ensure_ascii=False),
    }
    body_lines = [f"# {meta['title']}", ""]
    body_lines.extend(statements)
    body_lines.append("")
    body_lines.append("## 合并记录")
    body_lines.append(f"- 合并于 {meta['updated_at']}")
    for item in items:
        body_lines.append(f"- 原条目 {item['id']}（保留原件，status: merged）：{item['statement']}")
    body_lines.append("")
    body_lines.append("## 说明")
    body_lines.append("本条由 tools/merge_memories.py 合并近似重复条目生成；被合并的原条目文件保留并标记 status: merged。")
    return {"meta": meta, "body": "\n".join(body_lines) + "\n", "members": items}


def index_row(meta: dict, relative: str) -> str:
    tags = meta.get("tags", "[]")
    try:
        tags_value = ", ".join(json.loads(tags))
    except (json.JSONDecodeError, TypeError):
        tags_value = str(tags)
    row = {
        "id": meta["id"], "title": meta["title"], "type": "long-term", "tags": tags_value,
        "summary": meta["summary"], "confidence": f"{float(meta['confidence']):.2f}",
        "updated_at": meta["updated_at"], "path": relative,
    }
    return cm.render_index_row(row, cm.INDEX_COLUMNS)


def rebuild_index(root: Path, drop_ids: set[str], new_rows: list[str]) -> None:
    path = root / "long-term" / "MEMORY-INDEX.md"
    with cm.locked_file(root, path):
        current = cm.read_text(path) if path.exists() else cm.LONG_TERM_INDEX_HEADER
        kept: list[str] = []
        for line in current.splitlines():
            stripped = line.strip()
            if stripped.startswith("|") and not set(stripped) <= set("|- :"):
                cells = [cell.strip() for cell in stripped.strip("|").split("|")]
                if cells and cells[0] in drop_ids:
                    continue
            kept.append(line)
        text = "\n".join(kept).rstrip() + "\n"
        for row in new_rows:
            text += row + "\n"
        cm.atomic_write_text(path, text)


def apply_plan(root: Path, plans: list[dict]) -> Path:
    """plans: [{merged:{meta,body,members}, new_row}]；先备份、先写新条目，再改旧条目和索引。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    parent = root / "backups" / "merge"
    parent.mkdir(parents=True, exist_ok=True)
    backup_dir = parent / stamp
    n = 2
    while backup_dir.exists():
        backup_dir = parent / f"{stamp}-{n}"
        n += 1
    backup_dir.mkdir(parents=True)
    index_path = root / "long-term" / "MEMORY-INDEX.md"
    rels = ["long-term/MEMORY-INDEX.md"]
    for plan in plans:
        for item in plan["merged"]["members"]:
            rels.append(item["path"].relative_to(root).as_posix())
    saved = []
    for rel in rels:
        src = root / rel
        if src.is_file():
            dst = backup_dir / "files" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            saved.append(rel)
    manifest = {
        "version": 1, "kind": "merge", "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "root": str(root), "backup_files": saved,
        "actions": [{"op": "merge", "new_id": p["merged"]["meta"]["id"], "members": [m["id"] for m in p["merged"]["members"]]} for p in plans],
    }
    cm.atomic_write_text(backup_dir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    lock = cm.ProcessLock(root / ".consolidate.lock", create=True)
    if not lock.acquire():
        raise SystemExit("另一个整理进程正在运行（.consolidate.lock 被占用），本次不合并。")
    try:
        drop_ids: set[str] = set()
        new_rows: list[str] = []
        for plan in plans:
            merged = plan["merged"]
            meta = merged["meta"]
            relative = f"long-term/entries/{mn.entry_filename(meta['id'], meta['title'], meta['summary'])}"
            target = root / relative
            if target.exists():
                raise SystemExit(f"拒绝覆盖已存在的合并目标：{target}")
            cm.locked_write_text(root, target, cm.render_frontmatter(meta) + "\n" + merged["body"])
            new_rows.append(index_row(meta, relative))
            for item in merged["members"]:
                old_meta = dict(item["meta"])
                old_meta["status"] = "merged"
                old_meta.setdefault("date", mn.date_part(str(old_meta.get("created_at", ""))))
                old_meta["merged_into"] = meta["id"]
                old_meta["updated_at"] = cm.isoformat_seconds(datetime.now().astimezone())
                _, body = cm.parse_frontmatter(cm.read_text(item["path"]))
                cm.locked_write_text(root, item["path"], cm.render_frontmatter(old_meta) + "\n" + body.strip("\n") + "\n")
                drop_ids.add(item["id"])
        rebuild_index(root, drop_ids, new_rows)
    finally:
        lock.release()
    return backup_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="保守合并长期记忆中的近似重复条目")
    parser.add_argument("--root", default=str(ROOT_DEFAULT))
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--max-groups", type=int, default=50)
    parser.add_argument("--apply", action="store_true", help="真正写入（默认只预览）")
    parser.add_argument("--report", default="", help="把分组明细写成 JSON")
    args = parser.parse_args(argv)
    if not 0.5 <= args.threshold <= 1.0:
        parser.error("--threshold 应在 0.5~1.0 之间")
    root = Path(args.root)
    now = datetime.now().astimezone()
    entries = load_entries(root)
    print(f"长期记忆条目（active，按索引）：{len(entries)}")
    pairs = candidate_pairs(entries)
    print(f"候选比对对：{len(pairs)}")
    groups = cluster(entries, pairs, args.threshold)
    groups.sort(key=len, reverse=True)
    groups = groups[: args.max_groups]
    print(f"相似簇（>={args.threshold}）：{len(groups)}")

    report: list[dict] = []
    plans: list[dict] = []
    for members in groups:
        merged = build_merged(entries, members, now, new_merge_id(root, now))
        report.append({
            "new_id": merged["meta"]["id"], "title": merged["meta"]["title"],
            "members": [{"id": item["id"], "title": item["title"], "statement": item["statement"][:160]} for item in merged["members"]],
        })
        print(f"\n[簇] {len(members)} 条 → {merged['meta']['id']}  {merged['meta']['title'][:50]}")
        for item in merged["members"]:
            print(f"   - {item['id']}  {item['title'][:50]}")
        if args.apply:
            plans.append({"merged": merged})
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\n报告已写入：{args.report}")
    if not args.apply:
        print("\n（预览模式，未改动任何文件；加 --apply 才会合并，且会先备份。）")
        return 0
    if not plans:
        print("\n没有需要合并的簇。")
        return 0
    backup_dir = apply_plan(root, plans)
    print(f"\n已合并 {len(plans)} 簇；成员原件已标 merged，索引只保留新 id 行。")
    print(f"备份与清单：{backup_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
