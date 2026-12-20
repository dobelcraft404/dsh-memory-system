#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""migrate_memory_names.py —— 把旧“日期前缀 + id”式记忆文件迁移到 v2 人类可读命名。

v2 契约见 memory_names.py：
  * archive/<domain>/<subdomain>/<YYYY-MM>/<标题摘要>-<6位稳定后缀>.md
  * long-term/entries/<摘要>-<6位稳定后缀>.md
  * short-term/<摘要>-<6位稳定后缀>.md
日期不再进文件名，固定在 frontmatter 的 date: YYYY-MM-DD；id 仍是主键。
2026-12 的月文件夹名保持不变。

默认只预览（dry-run，不写任何文件）；--apply 才会先完整备份再改名/改 frontmatter/
更新索引与状态里的旧路径引用。脚本可重复执行（幂等）。--rollback 备份目录 可回滚。

这是维护脚本，不在 DSH 的常驻 MCP 工具里。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT_DEFAULT = Path(__file__).resolve().parent.parent
if str(ROOT_DEFAULT) not in sys.path:
    sys.path.insert(0, str(ROOT_DEFAULT))

import memory_names as mn  # noqa: E402
import memory_system as ms  # noqa: E402

BACKUP_REL = Path("backups") / "memory-names"
REF_EXACT = (
    "archive/INDEX.md",
    "long-term/MEMORY-INDEX.md",
    "mid-term/MEMORY-INDEX.md",
    "SUGGESTIONS.md",
    ".obsidian/workspace.json",
    "state/kb_index_manifest.json",
    "state/last_run.json",
)
SHORT_SUMMARY_LIMIT = 160


class MigrationError(RuntimeError):
    pass


@dataclass
class Change:
    old: str
    new: str
    kind: str  # archive | long-term | short-term
    text: str


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _short_summary(value: Any, limit: int = SHORT_SUMMARY_LIMIT) -> str:
    flat = re.sub(r"\s+", " ", str(value).replace("\r", " ").replace("\n", " ")).strip()
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _render_short_meta(meta: dict[str, Any]) -> str:
    """与 produce_short_term.render_entry 对齐的极简 YAML 子集渲染。"""
    lines = ["---"]
    for key, value in meta.items():
        if isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, (int, float)):
            rendered = json.dumps(value, ensure_ascii=False)
        elif isinstance(value, (list, tuple)):
            rendered = json.dumps([str(item) for item in value], ensure_ascii=False)
        else:
            rendered = json.dumps(str(value), ensure_ascii=False)
        lines.append(f"{key}: {rendered}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _short_statement(body: str) -> str:
    value = body.lstrip("\n")
    value = re.sub(r"^#\s+[^\n]*\n+", "", value, count=1)
    return value.strip()


def _ensure_date_line(text: str, date_value: str) -> str:
    """旧条目缺 date 时，在 frontmatter 的 created_at 行之前插入（固定位置）。"""
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---\n", 4)
    if end < 0:
        return text
    head_lines = text[4:end].split("\n")
    if any(line.strip().startswith("date:") for line in head_lines):
        return text
    new_line = f'date: {json.dumps(date_value, ensure_ascii=False)}'
    out: list[str] = []
    inserted = False
    for line in head_lines:
        if not inserted and line.strip().startswith("created_at:"):
            out.append(new_line)
            inserted = True
        out.append(line)
    if not inserted:
        out.append(new_line)
    return "---\n" + "\n".join(out) + text[end:]


def _replace_paths(text: str, pairs: list[tuple[str, str]]) -> str:
    for old, new in pairs:
        if old in text:
            text = text.replace(old, new)
    return text


def _choose_target(root: Path, old_rel: str, new_rel: str, claimed: dict[str, str], errors: list[str]) -> None:
    key = new_rel.casefold()
    if key in claimed and claimed[key] != old_rel:
        errors.append(f"目标名冲突：{old_rel} 与 {claimed[key]} 都要改名为 {new_rel}")
        return
    claimed[key] = old_rel
    if new_rel != old_rel and new_rel.casefold() != old_rel.casefold():
        target = root / new_rel
        if target.exists():
            errors.append(f"目标文件已存在，拒绝覆盖：{new_rel}（来源 {old_rel}）")


def plan(root: Path) -> dict[str, Any]:
    changes: list[Change] = []
    errors: list[str] = []
    claimed: dict[str, str] = {}
    skipped: list[str] = []

    # 1) archive 笔记：文件名 = title 摘要；跳过根索引与月索引。
    archive_root = root / "archive"
    if archive_root.is_dir():
        for path in sorted(archive_root.rglob("*.md")):
            rel = path.relative_to(root).as_posix()
            if path.name == "INDEX.md":
                continue
            text = _read(path)
            meta, body = ms.parse_frontmatter(text)
            if not meta or not str(meta.get("id", "")).strip():
                skipped.append(rel)
                continue
            note_id = str(meta["id"]).strip()
            title = ms.one_line(str(meta.get("title", "")).strip())
            if not title:
                skipped.append(rel)
                continue
            new_rel = (path.parent.relative_to(root) / mn.archive_filename(title, note_id)).as_posix()
            _choose_target(root, rel, new_rel, claimed, errors)
            date_value = mn.memory_date(meta) or mn.date_part(ms.now_iso())
            new_text = _ensure_date_line(text, date_value)
            changes.append(Change(rel, new_rel, "archive", new_text))

    # 2) 长期/已降级条目（都在 long-term/entries 下，status 可能是 mid-term）。
    entries_root = root / "long-term" / "entries"
    if entries_root.is_dir():
        for path in sorted(entries_root.rglob("*.md")):
            rel = path.relative_to(root).as_posix()
            text = _read(path)
            meta, _body = ms.parse_frontmatter(text)
            note_id = str(meta.get("id", "")).strip()
            if not note_id:
                errors.append(f"长期条目缺少 id，无法迁移：{rel}")
                continue
            title = ms.one_line(str(meta.get("title", "")).strip())
            summary = ms.one_line(str(meta.get("summary", "")).strip())
            new_rel = (path.parent.relative_to(root) / mn.entry_filename(note_id, title, summary)).as_posix()
            _choose_target(root, rel, new_rel, claimed, errors)
            date_value = mn.memory_date(meta) or mn.date_part(ms.now_iso())
            new_text = _ensure_date_line(text, date_value)
            changes.append(Change(rel, new_rel, "long-term", new_text))

    # 3) 短期记忆：README 等说明文件保持不动；笔记补齐 type/date/summary/status。
    short_root = root / "short-term"
    if short_root.is_dir():
        for path in sorted(short_root.glob("*.md")):
            rel = path.relative_to(root).as_posix()
            if path.name.upper() == "README.MD":
                continue
            text = _read(path)
            meta, body = ms.parse_frontmatter(text)
            note_id = str(meta.get("id", "")).strip()
            if not note_id:
                skipped.append(rel)
                continue
            title = ms.one_line(str(meta.get("title", "")).strip()) or path.stem
            statement = _short_statement(body)
            summary = _short_summary(meta.get("summary") or statement or title)
            date_value = mn.memory_date(meta) or mn.date_part(ms.now_iso())
            new_rel = (Path("short-term") / mn.entry_filename(note_id, title, summary)).as_posix()
            _choose_target(root, rel, new_rel, claimed, errors)
            new_meta: dict[str, Any] = {
                "id": note_id,
                "title": title,
                "type": "short-term",
                "date": date_value,
                "created_at": str(meta.get("created_at", "") or ms.now_iso()),
                "updated_at": str(meta.get("updated_at", "") or meta.get("created_at", "") or ms.now_iso()),
                "tags": meta.get("tags", []) if isinstance(meta.get("tags"), list) else [],
                "summary": summary,
                "importance": meta.get("importance", 0.7),
                "source": str(meta.get("source", "")),
                "status": str(meta.get("status", "active") or "active"),
                "producer": str(meta.get("producer", "produce_short_term.py") or "produce_short_term.py"),
            }
            for key, value in meta.items():
                if key not in new_meta:
                    new_meta[key] = value
            new_text = _render_short_meta(new_meta) + body
            if not new_text.endswith("\n"):
                new_text += "\n"
            changes.append(Change(rel, new_rel, "short-term", new_text))

    if errors:
        raise MigrationError("；".join(errors[:8]) + (f"（另有 {len(errors) - 8} 项）" if len(errors) > 8 else ""))

    pairs = sorted(((c.old, c.new) for c in changes if c.old != c.new), key=lambda item: (-len(item[0]), item[0]))
    for change in changes:
        change.text = _replace_paths(change.text, pairs)

    # 4) 索引/建议/清单/缓存里的旧路径引用。
    ref_files: list[Path] = []
    for rel in REF_EXACT:
        candidate = root / rel
        if candidate.is_file():
            ref_files.append(candidate)
    archive_dir = root / "archive"
    if archive_dir.is_dir():
        ref_files.extend(sorted(archive_dir.rglob("INDEX.md")))
    cache_dir = root / "state" / "session-cache"
    if cache_dir.is_dir():
        ref_files.extend(sorted(cache_dir.glob("*.json")))
    ref_updates: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for path in ref_files:
        rel = path.relative_to(root).as_posix()
        if rel in seen:
            continue
        seen.add(rel)
        try:
            old_text = _read(path)
        except (OSError, UnicodeDecodeError):
            continue
        new_text = _replace_paths(old_text, pairs)
        if new_text != old_text:
            if path.suffix.lower() == ".json":
                try:
                    json.loads(new_text)
                except json.JSONDecodeError as exc:
                    raise MigrationError(f"替换后 JSON 校验失败：{rel}: {exc}") from exc
            ref_updates.append((rel, old_text, new_text))

    return {"changes": changes, "ref_updates": ref_updates, "skipped": skipped}


def summarize(plan_data: dict[str, Any]) -> dict[str, Any]:
    changes: list[Change] = plan_data["changes"]
    by_kind: dict[str, dict[str, int]] = {}
    for kind in ("archive", "long-term", "short-term"):
        items = [c for c in changes if c.kind == kind]
        by_kind[kind] = {"notes": len(items), "renamed": sum(c.old != c.new for c in items)}
    renamed_total = sum(c.old != c.new for c in changes)
    return {
        "notes": len(changes),
        "renamed": renamed_total,
        "ref_files_to_update": len(plan_data["ref_updates"]),
        "by_kind": by_kind,
        "skipped": len(plan_data["skipped"]),
    }


def _new_backup_dir(root: Path) -> Path:
    parent = root / BACKUP_REL
    parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = parent / f"{stamp}-{os.getpid()}"
    n = 2
    while candidate.exists():
        candidate = parent / f"{stamp}-{os.getpid()}-{n}"
        n += 1
    candidate.mkdir(parents=True)
    return candidate


def apply_plan(root: Path, plan_data: dict[str, Any]) -> dict[str, Any]:
    changes: list[Change] = plan_data["changes"]
    actual_changes = [c for c in changes if c.old != c.new or _read(root / c.old) != c.text]
    ref_updates: list[tuple[str, str, str]] = plan_data["ref_updates"]
    if not actual_changes and not ref_updates:
        return {"backup_dir": None, "renamed": 0, "written": 0, "ref_files_updated": 0}

    backup_dir = _new_backup_dir(root)
    files_dir = backup_dir / "files"
    backed: list[str] = []
    for change in actual_changes:
        dst = files_dir / change.old
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / change.old, dst)
        backed.append(change.old)
    for rel, old_text, _new_text in ref_updates:
        dst = files_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dst)
        backed.append(rel)
    manifest = {
        "version": 1,
        "kind": "memory-names-v2",
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "root": str(root),
        "backup_files": backed,
        "renames": [{"old": c.old, "new": c.new, "kind": c.kind} for c in actual_changes],
        "ref_updates": [rel for rel, _old, _new in ref_updates],
    }
    ms.atomic_write_text(backup_dir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    # 先写新内容到旧路径（原子写），再逐个改名；失败时备份目录里仍有完整原件。
    for change in actual_changes:
        old_path = root / change.old
        if _read(old_path) != change.text:
            ms.atomic_write_text(old_path, change.text)
        if change.old != change.new:
            target = root / change.new
            if target.exists():
                raise MigrationError(f"迁移中途发现目标已存在：{change.new}")
            target.parent.mkdir(parents=True, exist_ok=True)
            old_path.rename(target)
    # 笔记改名全部成功后再更新索引/清单/缓存引用。
    for rel, _old_text, new_text in ref_updates:
        ms.atomic_write_text(root / rel, new_text)
    return {
        "backup_dir": str(backup_dir),
        "renamed": sum(c.old != c.new for c in actual_changes),
        "written": len(actual_changes),
        "ref_files_updated": len(ref_updates),
    }


def rollback(root: Path, backup_dir: Path) -> dict[str, int]:
    backup_dir = backup_dir.resolve()
    if not backup_dir.is_relative_to((root / BACKUP_REL).resolve()):
        raise MigrationError(f"拒绝回滚：备份目录不在 {BACKUP_REL} 之下：{backup_dir}")
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise MigrationError(f"备份清单不存在：{manifest_path}")
    manifest = json.loads(_read(manifest_path))
    if manifest.get("kind") != "memory-names-v2":
        raise MigrationError("备份清单不是 memory-names-v2")
    allowed_roots = [(root / "archive").resolve(), (root / "long-term").resolve(), (root / "short-term").resolve()]
    removed = 0
    for item in manifest.get("renames", []):
        old_path = (root / item["old"]).resolve()
        new_path = (root / item["new"]).resolve()
        if not any(new_path.is_relative_to(base) for base in allowed_roots):
            raise MigrationError(f"拒绝回滚越界路径：{new_path}")
        if old_path != new_path and new_path.is_file() and not old_path.exists():
            new_path.unlink()
            removed += 1
    restored = 0
    files_dir = backup_dir / "files"
    for src in sorted(files_dir.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(files_dir)
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        restored += 1
    return {"removed_new_paths": removed, "restored_files": restored}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把记忆文件迁移到 v2 人类可读命名（默认预览）")
    parser.add_argument("--root", default=str(ROOT_DEFAULT))
    parser.add_argument("--apply", action="store_true", help="先备份再真正写入")
    parser.add_argument("--rollback", metavar="BACKUP_DIR", help="按备份目录回滚到迁移前")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--show", type=int, default=6, help="预览时每类展示的改名样例数")
    args = parser.parse_args(argv)
    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        print(f"migrate_memory_names: error: root not found: {root}", file=sys.stderr)
        return 2
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(ms.file_lock(root / ".locks" / "memory-names.lock"))
            if args.rollback:
                result = rollback(root, Path(args.rollback))
                print(json.dumps({"ok": True, **result}, ensure_ascii=False) if args.json else f"已回滚：删除新路径 {result['removed_new_paths']} 个，恢复文件 {result['restored_files']} 个。")
                return 0
            plan_data = plan(root)
            summary = summarize(plan_data)
            if args.apply:
                applied = apply_plan(root, plan_data)
                payload = {"ok": True, "mode": "apply", **summary, **applied}
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    print(f"notes={summary['notes']} renamed={applied['renamed']} written={applied['written']} ref_files_updated={applied['ref_files_updated']}")
                    if applied.get("backup_dir"):
                        print(f"backup={applied['backup_dir']}")
                        print(f"rollback=python tools/migrate_memory_names.py --root \"{root}\" --rollback \"{applied['backup_dir']}\"")
                    else:
                        print("无改动（已是最新命名）。")
                return 0
            if args.json:
                print(json.dumps({"ok": True, "mode": "dry-run", **summary}, ensure_ascii=False, indent=2))
            else:
                print(f"[preview] notes={summary['notes']} renamed={summary['renamed']} ref_files_to_update={summary['ref_files_to_update']} skipped={summary['skipped']}")
                for kind in ("archive", "long-term", "short-term"):
                    items = [c for c in plan_data["changes"] if c.kind == kind]
                    print(f"{kind}: notes={len(items)} renamed={sum(1 for c in items if c.old != c.new)}")
                    shown = 0
                    for change in items:
                        if change.old == change.new:
                            continue
                        print(f"  {Path(change.old).name}\n    -> {Path(change.new).name}")
                        shown += 1
                        if shown >= args.show:
                            break
                for rel, _old, _new in plan_data["ref_updates"]:
                    print(f"ref: {rel}")
                if plan_data["skipped"]:
                    print("skipped:", ", ".join(plan_data["skipped"][:10]))
            return 0
    except ms.LockTimeout as exc:
        print(f"migrate_memory_names: error: {exc}", file=sys.stderr)
        return 2
    except (MigrationError, OSError, ValueError) as exc:
        print(f"migrate_memory_names: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
