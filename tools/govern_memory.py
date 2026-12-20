#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""govern_memory.py —— 记忆系统的容量治理、残留隔离与回滚（默认只预览）。

子命令：
  audit                         只读体检：索引/文件一致性、层分布、残留候选与备份占用
  rebalance --max-long-term N   把长期层超出容量的条目按“低置信度、较久未更新优先”
                                降级到中期层（容量降级，confidence 不变）
  quarantine                    把历史自测/旧备份/孤儿临时产物移出仓库到隔离区
  restore --backup-dir DIR      按治理备份目录里的 manifest.json 回滚（重新拷回）

安全模型：
  * 所有写操作先取得 consolidate 的进程锁，避免与后台整理并发；再取治理文件锁。
  * 写入前把将受影响的文件复制到 <root>/backups/governance/<stamp>-<kind>/files/；
    同目录 manifest.json 记录计划动作（先落盘再执行）。
  * 记忆条目不删除：rebalance 只移动索引归属并改写 frontmatter；quarantine 只移动
    残留文件到仓库外的隔离区。restore 会把文件重新拷回，隔离区副本保留。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT_DEFAULT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DEFAULT))

import consolidate_memory as cm  # noqa: E402

QUARANTINE_DEFAULT = Path.home() / "dsh-memory-backup" / "quarantine"

# 仅限明确的历史自测/旧备份/孤儿产物；绝不包含活跃状态、记忆层、日记或当前源码。
RESIDUE_EXACT = [
    ".tmp-consolidate-test",
    "tests/tmp-consolidate",
    "tests/tmp-e2e",
    "tests/tmp-relation",
    "state/consolidate_memory.lead-snapshot.py",
    "state/producer_state.json.bak-20261106",
    "logs/dump-config.txt",
    "logs/task-stdout.log",
    "windows/register-tasks.ps1.bak-20261108d",
    "tests/smoke_mcp.py.bak-20261215-silent",
]
RESIDUE_GLOBS = ["*.bak-*", ".write-probe-*.tmp", "backups/kb_sync/20261217-*"]


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _size(path: Path) -> tuple[int, int]:
    """返回 (文件数, 字节数) 或 (1, size)。不跟随符号链接。"""
    if path.is_symlink() or path.is_file():
        return 1, path.stat().st_size
    files = 0
    total = 0
    for base, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if not (Path(base) / d).is_symlink()]
        for name in names:
            try:
                total += (Path(base) / name).stat().st_size
                files += 1
            except OSError:
                pass
    return files, total


def residue_candidates(root: Path) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for rel in RESIDUE_EXACT:
        path = root / rel
        if path.exists() or path.is_symlink():
            key = str(path).casefold()
            if key not in seen:
                seen.add(key)
                found.append(path)
    for pattern in RESIDUE_GLOBS:
        for path in sorted(root.glob(pattern)):
            key = str(path).casefold()
            if key not in seen:
                seen.add(key)
                found.append(path)
    return found


def _inside(base: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def _new_backup_dir(root: Path, kind: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    parent = root / "backups" / "governance"
    parent.mkdir(parents=True, exist_ok=True)
    candidate = parent / f"{stamp}-{kind}"
    n = 2
    while candidate.exists():
        candidate = parent / f"{stamp}-{kind}-{n}"
        n += 1
    candidate.mkdir(parents=True)
    return candidate


def _write_manifest(backup_dir: Path, manifest: dict) -> None:
    cm.atomic_write_text(backup_dir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")


def _backup_copies(root: Path, backup_dir: Path, relatives: list[str]) -> list[str]:
    saved: list[str] = []
    for rel in relatives:
        src = root / rel
        if src.is_file():
            dst = backup_dir / "files" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            saved.append(rel)
    return saved


class _Mutation:
    """取得进程锁与治理锁的上下文。"""

    def __init__(self, root: Path):
        self.root = root
        self.lock: cm.ProcessLock | None = None
        self.fh_ctx = None

    def __enter__(self):
        (self.root / ".locks").mkdir(parents=True, exist_ok=True)
        self.lock = cm.ProcessLock(self.root / ".consolidate.lock", create=True)
        if not self.lock.acquire():
            raise SystemExit("另一个整理/治理进程正在运行（.consolidate.lock 被占用），本次不修改任何文件")
        self.fh_ctx = cm.file_lock(self.root / ".locks" / "governance.lock", timeout=10.0)
        self.fh_ctx.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.fh_ctx is not None:
                self.fh_ctx.__exit__(exc_type, exc, tb)
        finally:
            if self.lock is not None:
                self.lock.release()
        return False


def _read_index(root: Path, layer: str) -> tuple[str, list[dict]]:
    relative = f"{layer}/MEMORY-INDEX.md"
    path = root / relative
    if not path.exists():
        return relative, []
    return relative, cm.parse_index_table(cm.read_text(path), cm.INDEX_COLUMNS)


def _index_text(header: str, rows: list[dict]) -> str:
    lines = [header.rstrip(), ""]
    lines.extend(cm.render_index_row(row, cm.INDEX_COLUMNS) for row in rows)
    return "\n".join(lines) + "\n"


def _parse_confidence(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def cmd_audit(root: Path) -> int:
    long_rel, long_rows = _read_index(root, "long-term")
    mid_rel, mid_rows = _read_index(root, "mid-term")
    report: dict = {"root": str(root), "layers": {}, "consistency": {}, "residue": []}
    for layer in ("long-term", "mid-term", "short-term"):
        base = root / layer
        files = list((base / "entries").glob("*.md")) if layer != "short-term" else list(base.glob("*.md"))
        files = [p for p in files if p.is_file()]
        report["layers"][layer] = {"files": len(files), "bytes": sum(p.stat().st_size for p in files)}
    status: dict[str, int] = {}
    confidence_buckets: dict[str, int] = {}
    for row in long_rows:
        layer = "long-term"
        path = root / row.get("path", "")
        if not row.get("id"):
            continue
        if not path.is_file():
            report["consistency"].setdefault("long_missing_files", []).append(row["id"])
            continue
        meta, _ = cm.parse_frontmatter(cm.read_text(path))
        key = str(meta.get("status", "")).strip().lower()
        status[key] = status.get(key, 0) + 1
        conf = _parse_confidence(row.get("confidence"))
        bucket = f"{conf:.2f}"
        confidence_buckets[bucket] = confidence_buckets.get(bucket, 0) + 1
    indexed_ids = {r.get("id") for r in long_rows + mid_rows if r.get("id")}
    all_files = [p for p in (root / "long-term" / "entries").glob("*.md")]
    orphans = []
    for path in all_files:
        meta, _ = cm.parse_frontmatter(cm.read_text(path))
        eid = str(meta.get("id", "")).strip() or path.stem
        if eid not in indexed_ids and str(meta.get("status", "active")).lower() == "active":
            orphans.append(eid)
    report["layers"]["long-term"]["index_rows"] = len(long_rows)
    report["layers"]["mid-term"]["index_rows"] = len(mid_rows)
    report["consistency"]["long_file_status"] = status
    report["consistency"]["long_confidence_buckets"] = dict(sorted(confidence_buckets.items()))
    report["consistency"]["active_long_entries_not_indexed"] = sorted(orphans)
    archive_rows: list[str] = []
    index = root / "archive" / "INDEX.md"
    if index.is_file():
        archive_rows = [ln for ln in index.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("|")]
    report["layers"]["archive"] = {"index_table_lines": max(0, len(archive_rows) - 2)}
    residue = []
    for path in residue_candidates(root):
        files, size = _size(path)
        residue.append({"path": str(path), "files": files, "bytes": size})
    report["residue"] = residue
    report["residue_total_bytes"] = sum(item["bytes"] for item in residue)
    gov = root / "backups" / "governance"
    if gov.is_dir():
        gf, gb = _size(gov)
        report["governance_backups"] = {"files": gf, "bytes": gb}
    else:
        report["governance_backups"] = {"files": 0, "bytes": 0}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_rebalance(root: Path, max_long_term: int, apply: bool) -> int:
    if max_long_term < 1:
        print("--max-long-term 必须 >= 1", file=sys.stderr)
        return 2
    long_rel, long_rows = _read_index(root, "long-term")
    mid_rel, mid_rows = _read_index(root, "mid-term")
    active = [r for r in long_rows if r.get("id") and (root / r.get("path", "")).is_file()]
    excess = max(0, len(active) - max_long_term)
    if excess == 0:
        print(f"长期层索引 {len(active)} 条，未超过上限 {max_long_term}，无需降级。")
        return 0
    # 保护：长期索引里的 status 必须是 active/空，且文件与索引 id 一致。
    candidates = []
    for row in active:
        path = root / row["path"]
        meta, _ = cm.parse_frontmatter(cm.read_text(path))
        if str(meta.get("status", "active")).strip().lower() != "active":
            continue
        if str(meta.get("id", "")).strip() and str(meta.get("id")).strip() != row["id"]:
            continue
        candidates.append(row)
    candidates.sort(key=lambda r: (_parse_confidence(r.get("confidence")), str(r.get("updated_at", "")), r["id"]))
    chosen = candidates[:excess]
    chosen_ids = {r["id"] for r in chosen}
    print(f"长期层 active {len(active)} 条，上限 {max_long_term}，计划容量降级 {len(chosen)} 条到 mid-term：")
    dist: dict[str, int] = {}
    for row in chosen:
        c = f"{_parse_confidence(row.get('confidence')):.2f}"
        dist[c] = dist.get(c, 0) + 1
    print("  降级置信度分布：" + ", ".join(f"{k}: {v}" for k, v in sorted(dist.items())))
    print("  示例：" + "; ".join(f"{r['id']} ({r['confidence']}, {r['updated_at']})" for r in chosen[:8]))
    if not apply:
        print("（预览模式，未改动任何文件；加 --apply 才会执行，且会先备份。）")
        return 0

    now = _now()
    stamp_iso = cm.isoformat_seconds(datetime.now().astimezone())
    kept_long = [r for r in long_rows if r.get("id") not in chosen_ids]
    new_mid_rows: list[dict] = []
    touched_files: list[str] = []
    planned: list[dict] = []
    for row in chosen:
        rel = row["path"]
        path = root / rel
        meta, body = cm.parse_frontmatter(cm.read_text(path))
        meta["type"] = "mid-term"
        meta["status"] = "mid-term"
        meta["demoted_at"] = stamp_iso
        meta["demotion_reason"] = "capacity"
        touched_files.append(rel)
        new_rel = rel
        moved = {
            "id": row["id"], "title": row.get("title", ""), "type": "mid-term",
            "tags": row.get("tags", "[]"), "summary": row.get("summary", ""),
            "confidence": f"{_parse_confidence(row.get('confidence')):.2f}",
            "updated_at": stamp_iso, "path": new_rel,
        }
        new_mid_rows.append(moved)
        planned.append({"op": "demote", "id": row["id"], "from": "long-term", "to": "mid-term", "path": rel, "new": meta, "body": body})
    # 保护：不应覆盖已有 mid 索引里的不同 path。
    mid_ids = {r.get("id") for r in mid_rows}
    if any(r["id"] in mid_ids for r in chosen):
        print("拒绝：待降级条目 id 已存在于 mid-term 索引，请先人工核对。", file=sys.stderr)
        return 3

    with _Mutation(root):
        backup_dir = _new_backup_dir(root, "rebalance")
        saved = _backup_copies(root, backup_dir, touched_files + [long_rel, mid_rel])
        manifest = {
            "version": 1, "kind": "rebalance", "created_at": stamp_iso, "root": str(root),
            "max_long_term": max_long_term, "backup_files": saved, "actions": planned,
        }
        _write_manifest(backup_dir, manifest)
        for row, meta_plan in zip(chosen, planned):
            path = root / row["path"]
            _, body = cm.parse_frontmatter(cm.read_text(path))
            new_meta = {k: v for k, v in row.items() if k in ()}
            text = cm.read_text(path)
            meta, _ = cm.parse_frontmatter(text)
            meta.update(meta_plan["new"])
            # 保留原始正文，不重排字段。
            body_text = text.split("---", 2)[2].lstrip("\n") if text.startswith("---") else meta_plan["body"]
            cm.locked_write_text(root, path, cm.render_frontmatter(meta) + "\n" + body_text)
        cm.locked_write_text(root, root / long_rel, _index_text(cm.LONG_TERM_INDEX_HEADER, kept_long))
        cm.locked_write_text(root, root / mid_rel, _index_text(cm.MID_TERM_INDEX_HEADER, mid_rows + new_mid_rows))
        manifest["completed_at"] = _now()
        _write_manifest(backup_dir, manifest)
    print(f"已降级 {len(chosen)} 条：long-term {len(long_rows)} -> {len(kept_long)}，mid-term {len(mid_rows)} -> {len(mid_rows) + len(new_mid_rows)}。")
    print(f"备份与清单：{backup_dir}")
    print(f"回滚：python tools/govern_memory.py restore --root {root} --backup-dir \"{backup_dir}\" --apply")
    return 0


def cmd_quarantine(root: Path, quarantine_root: Path, apply: bool) -> int:
    candidates = residue_candidates(root)
    if not candidates:
        print("没有发现需要隔离的残留候选。")
        return 0
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest_base = quarantine_root / stamp
    print(f"将隔离 {len(candidates)} 项到 {dest_base}：")
    total = 0
    for path in candidates:
        files, size = _size(path)
        total += size
        rel = path.relative_to(root).as_posix()
        print(f"  {rel}  ({files} files, {size} bytes)")
    print(f"合计 {total} bytes；记忆层、活跃 state、日记、当前源码均不在清单内。")
    if not apply:
        print("（预览模式，未改动任何文件；加 --apply 才会移动，且会先备份。）")
        return 0
    with _Mutation(root):
        backup_dir = _new_backup_dir(root, "quarantine")
        actions = []
        for path in candidates:
            rel = path.relative_to(root).as_posix()
            actions.append({"op": "move", "source": rel, "quarantine": str((dest_base / rel).resolve())})
        manifest = {"version": 1, "kind": "quarantine", "created_at": _now(), "root": str(root), "actions": actions}
        _write_manifest(backup_dir, manifest)
        moved = 0
        for action in actions:
            src = (root / action["source"]).resolve()
            dst = Path(action["quarantine"])
            if not _inside(root, src) or src.resolve() == root.resolve():
                print(f"跳过越界来源：{action['source']}", file=sys.stderr)
                continue
            if not src.exists() and not src.is_symlink():
                continue
            if not _inside(quarantine_root, dst):
                print(f"跳过越界目标：{dst}", file=sys.stderr)
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                print(f"跳过已存在目标：{dst}", file=sys.stderr)
                continue
            shutil.move(str(src), str(dst))
            moved += 1
        manifest["moved"] = moved
        manifest["completed_at"] = _now()
        _write_manifest(backup_dir, manifest)
    print(f"已移动 {moved} 项到隔离区；清单：{backup_dir / 'manifest.json'}")
    print(f"回滚：python tools/govern_memory.py restore --root {root} --backup-dir \"{backup_dir}\" --apply")
    return 0


def cmd_restore(root: Path, backup_dir: Path, apply: bool) -> int:
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        print(f"找不到清单：{manifest_path}", file=sys.stderr)
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if Path(manifest.get("root", "")).resolve() != root.resolve():
        print("拒绝：清单记录的 root 与 --root 不一致。", file=sys.stderr)
        return 3
    kind = manifest.get("kind")
    files_dir = backup_dir / "files"
    planned: list[str] = []
    if kind == "quarantine":
        for a in manifest.get("actions", []):
            if a.get("op") == "move":
                planned.append(f"copy {a['quarantine']} -> {root / a['source']}")
        if not apply:
            print("将回滚隔离移动：\n  " + "\n  ".join(planned)); return 0
        with _Mutation(root):
            restored = 0
            for a in manifest.get("actions", []):
                src = Path(a["quarantine"])
                dst = (root / a["source"]).resolve()
                if not _inside(root, dst):
                    print(f"跳过越界目标：{dst}", file=sys.stderr); continue
                if not src.exists():
                    print(f"隔离副本不存在，跳过：{src}", file=sys.stderr); continue
                if dst.exists():
                    print(f"目标已存在，跳过：{dst}", file=sys.stderr); continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.is_dir():
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)
                restored += 1
        print(f"已从隔离区拷回 {restored} 项（隔离区副本保留）。")
        return 0
    if kind == "rebalance":
        for f in manifest.get("backup_files", []):
            planned.append(f"copy {files_dir / f} -> {root / f}")
        if not apply:
            print("将按备份回滚以下文件：\n  " + "\n  ".join(planned)); return 0
        with _Mutation(root):
            restored = 0
            for f in manifest.get("backup_files", []):
                src = files_dir / f
                dst = (root / f).resolve()
                if not _inside(root, dst) or not src.is_file():
                    print(f"跳过无效备份项：{f}", file=sys.stderr); continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_name(dst.name + ".restore.tmp")
                shutil.copy2(src, tmp)
                os.replace(tmp, dst)
                restored += 1
        print(f"已从治理备份恢复 {restored} 个文件。")
        return 0
    print(f"不支持的清单类型：{kind}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DSH 记忆系统治理：审计 / 容量降级 / 残留隔离 / 回滚")
    parser.add_argument("--root", default=str(ROOT_DEFAULT))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("audit", help="只读体检")
    p_reb = sub.add_parser("rebalance", help="把长期层超额条目容量降级到中期层")
    p_reb.add_argument("--max-long-term", type=int, default=800)
    p_reb.add_argument("--apply", action="store_true")
    p_q = sub.add_parser("quarantine", help="把历史残留移到隔离区")
    p_q.add_argument("--quarantine-root", default=str(QUARANTINE_DEFAULT))
    p_q.add_argument("--apply", action="store_true")
    p_r = sub.add_parser("restore", help="按 manifest 回滚")
    p_r.add_argument("--backup-dir", required=True)
    p_r.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.root)
    if not root.is_dir():
        print(f"root 不存在：{root}", file=sys.stderr)
        return 2
    if args.command == "audit":
        return cmd_audit(root)
    if args.command == "rebalance":
        return cmd_rebalance(root, args.max_long_term, args.apply)
    if args.command == "quarantine":
        return cmd_quarantine(root, Path(args.quarantine_root), args.apply)
    if args.command == "restore":
        return cmd_restore(root, Path(args.backup_dir), args.apply)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
