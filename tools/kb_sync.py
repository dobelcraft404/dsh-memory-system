#!/usr/bin/env python3
"""Obsidian <-> DSH memory archive bridge.

The Obsidian vault root is the memory-system root.  Only ``archive/`` is the
human/agent-editable knowledge layer.  This tool keeps ``archive/INDEX.md`` and
the managed archive frontmatter fields in sync with notes created, edited,
renamed or deleted in Obsidian, and provides a deep full-text search CLI.

Usage (run from anywhere; defaults to the parent of tools/):
    python tools/kb_sync.py                 # dry-run: show what would change
    python tools/kb_sync.py --apply         # sync INDEX + managed frontmatter
    python tools/kb_sync.py --check         # exit 1 if drift, 0 if in sync
    python tools/kb_sync.py --search 查询   # full-text search over note bodies

Design rules:
  * Note bodies are never rewritten; only managed frontmatter keys are
    normalised (unknown keys such as aliases/cssclasses are preserved).
  * INDEX.md is rebuilt deterministically; existing row order is kept and new
    notes are appended sorted by (created_at, id).
  * Every --apply that changes files first makes timestamped backups under
    backups/kb_sync/.
  * Locks: .locks/kb_sync.lock then .locks/archive.lock (same lock as the MCP
    archive_write), so MCP writes and sync runs never overwrite each other.
"""
from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import json
import os
import re
import shutil
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DEFAULT = TOOLS_DIR.parent
if str(ROOT_DEFAULT) not in sys.path:
    sys.path.insert(0, str(ROOT_DEFAULT))

import memory_system as ms  # noqa: E402
import memory_names as mn  # noqa: E402

COLUMNS = ["id", "title", "domain", "subdomain", "tags", "summary", "path", "created_at", "status"]
MANAGED_ORDER = ["id", "title", "domain", "subdomain", "date", "created_at", "tags", "summary", "status"]
INDEX_REL = "archive/INDEX.md"
FOLDER_INDEX_NAME = "INDEX.md"
MONTH_DIR_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")
FOLDER_INDEX_MARKER = "> 自动生成，勿手工编辑 · 由 `tools/kb_sync.py` / `archive_write` 维护"
MANIFEST_REL = "state/kb_index_manifest.json"
BACKUP_REL = "backups/kb_sync"
MAX_ROWS_IN_JSON = 50
_FULLTEXT_CACHE: dict[str, tuple[Any, ...]] = {}

KEY_RE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_-]*):(?:\s*(.*))?$")
H1_RE = re.compile(r"^\s{0,3}#\s+(.+?)\s*#*\s*$", re.M)


class SyncError(RuntimeError):
    """Fatal sync error; nothing is written when this is raised."""


# ---------------------------------------------------------------------------
# Tolerant YAML-subset frontmatter handling (accepts what Obsidian writes)
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def split_frontmatter(text: str) -> tuple[list[str] | None, str]:
    """Return (raw frontmatter lines or None, body). Requires a closing --- line."""
    norm = normalize_text(text)
    if not norm.startswith("---\n"):
        return None, norm
    lines = norm.split("\n")
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return lines[1:index], "\n".join(lines[index + 1 :])
    return None, norm


def _parse_scalar(value: str) -> Any:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return ms._unquote_yaml(value)
    return value


def parse_fields(raw_lines: list[str]) -> dict[str, Any]:
    """Parse top-level scalar / flow-list / block-list fields.

    Supports both ``tags: ["a", "b"]`` (written by memory_system.py) and the
    YAML block list that Obsidian's Properties editor writes:
        tags:
          - a
          - b
    Nested mappings (e.g. metadata:) are ignored for INDEX purposes.
    """
    meta: dict[str, Any] = {}
    i = 0
    while i < len(raw_lines):
        line = raw_lines[i]
        match = KEY_RE.match(line)
        if not match:
            i += 1
            continue
        key = match.group(1)
        value = (match.group(2) or "").strip()
        j = i + 1
        while j < len(raw_lines) and (
            raw_lines[j].startswith((" ", "\t")) or raw_lines[j].startswith("- ")
        ):
            j += 1
        if value == "" and j > i + 1:
            items: list[str] = []
            for tail in raw_lines[i + 1 : j]:
                stripped = tail.strip()
                if stripped.startswith("- "):
                    items.append(str(_parse_scalar(stripped[2:])))
            if items:
                meta[key] = items
            else:
                meta[key] = ""
        elif value.startswith("[") and value.endswith("]"):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    meta[key] = [str(item) for item in parsed]
                else:
                    meta[key] = value
            except json.JSONDecodeError:
                meta[key] = [str(_parse_scalar(v)) for v in value[1:-1].split(",") if v.strip()]
        else:
            meta[key] = _parse_scalar(value)
        i = j
    return meta


def split_blocks(raw_lines: list[str]) -> tuple[list[str], list[tuple[str | None, list[str]]]]:
    """Split frontmatter into preamble and top-level key blocks (verbatim)."""
    preamble: list[str] = []
    blocks: list[tuple[str | None, list[str]]] = []
    for line in raw_lines:
        match = KEY_RE.match(line)
        if match:
            blocks.append((match.group(1), [line]))
        elif blocks:
            blocks[-1][1].append(line)
        else:
            preamble.append(line)
    return preamble, blocks


def canonical_line(key: str, value: Any) -> str:
    if key == "tags":
        return f"tags: {ms.yaml_list(list(value))}"
    return f"{key}: {ms.yaml_quote(str(value))}"


def render_note(managed: dict[str, Any], raw_lines: list[str] | None, body: str) -> str:
    """按固定字段顺序输出；未知 frontmatter 键（aliases/cssclasses 等）原样保留在后。

    v2：日期固定为 ``date``，位于 subdomain 之后、created_at 之前；渲染顺序与
    ``memory_system._render_archive_markdown`` 一致，新写入的笔记同步零漂移。
    """
    preamble: list[str] = []
    blocks: list[tuple[str | None, list[str]]] = []
    if raw_lines is not None:
        preamble, blocks = split_blocks(raw_lines)
    out: list[str] = list(preamble)
    for key in MANAGED_ORDER:
        out.append(canonical_line(key, managed[key]))
    for key, lines in blocks:
        if key is not None and key in managed:
            continue  # managed 键已按固定顺序输出；重复键折叠
        out.extend(lines)
    return "---\n" + "\n".join(out) + "\n---\n\n" + body.lstrip("\n")

# ---------------------------------------------------------------------------
# Discovery & derivation
# ---------------------------------------------------------------------------


def infer_taxonomy(rel_path: str) -> tuple[str, str]:
    parts = rel_path.split("/")
    # archive/<domain>/<subdomain>/<YYYY-MM>/<file>
    if len(parts) >= 5 and parts[1] != "inbox":
        return ms._sanitize_domain(parts[1], "inbox"), ms._sanitize_domain(parts[2], "unsorted")
    return "inbox", "unsorted"


def first_h1(body: str) -> str:
    match = H1_RE.search(body)
    return match.group(1).strip() if match else ""


def file_created_iso(path: Path) -> str:
    stat = path.stat()
    ts = getattr(stat, "st_birthtime", None) or stat.st_ctime or stat.st_mtime
    return datetime.fromtimestamp(ts).astimezone().replace(microsecond=0).isoformat()


def body_hash_of(body: str) -> str:
    return hashlib.sha256(body.lstrip("\n").encode("utf-8")).hexdigest()


def discover_notes(root: Path) -> list[Path]:
    archive = root / "archive"
    if not archive.is_dir():
        raise SyncError(f"archive directory not found: {archive}")
    index_path = (root / INDEX_REL).resolve()
    notes: list[Path] = []
    for path in archive.rglob("*.md"):
        if not path.is_file():
            continue
        if path.name == FOLDER_INDEX_NAME and (path.resolve() == index_path or MONTH_DIR_RE.fullmatch(path.parent.name)):
            continue  # 总索引或月文件夹的自动摘要索引，不是记忆正文
        rel_parts = path.relative_to(archive).parts
        if any(part.startswith(".") for part in rel_parts):
            continue  # .trash, .obsidian, temp files
        notes.append(path)
    notes.sort(key=lambda p: p.relative_to(root).as_posix())
    return notes


def load_manifest(root: Path) -> dict[str, Any]:
    path = root / MANIFEST_REL
    if not path.exists():
        return {"version": 1, "notes": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"manifest unreadable: {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("notes", {}), dict):
        raise SyncError(f"manifest has an unexpected shape: {path}")
    return data


def _obsidian_link(rel_path: str, title: str = "") -> str:
    """笔记的 Obsidian 双链；文件名含会破坏双链的字符时退回普通文本。"""
    stem = Path(rel_path).stem
    if re.search(r"[#^\[\]|]", stem):
        return title or stem
    return f"[[{stem}]]"


def render_month_index(root: Path, folder_rel: str, rows: list[dict[str, Any]]) -> str:
    """把一个 YYYY-MM 文件夹里的记忆压成“摘要的摘要”索引（纯函数、确定性）。

    两层信息：
      * 摘要的摘要：每条记忆的 summary 再压成一句微摘要，串成一段本月速览；
      * 记忆清单：双链 + 标题 + 日期 + 原摘要 + 标签，供点进去读全文。
    """
    parts = folder_rel.split("/")
    month = parts[-1]
    taxonomy = " / ".join(parts[1:-1])
    items = [dict(row) for row in rows]
    items.sort(key=lambda row: (str(row.get("created_at", "")), str(row.get("id", ""))), reverse=True)

    dates = sorted(filter(None, (mn.date_part(row.get("date", "")) or mn.date_part(row.get("created_at", "")) for row in items)))
    date_span = dates[0] if len(dates) <= 1 else f"{dates[0]} → {dates[-1]}"
    ups = max(1, len(parts) - 1)
    lines: list[str] = [
        f"# {month} · {taxonomy} 记忆索引",
        "",
        FOLDER_INDEX_MARKER,
        f"> 收录 **{len(items)}** 条 · {date_span} · [↑ 返回归档总索引]({'../' * ups}INDEX.md)",
    ]
    tag_counts: Counter[str] = Counter()
    for row in items:
        for tag in str(row.get("tags", "")).split(","):
            tag = tag.strip()
            if tag:
                tag_counts[tag] += 1
    if tag_counts:
        top_tags = sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
        lines.append("> 高频标签：" + " · ".join(f"{tag}（{count}）" for tag, count in top_tags))

    micros = [mn.condense_summary(row.get("summary", ""), row.get("title", ""), 40) for row in items]
    overview = "；".join(micros)
    lines += [
        "",
        "## 摘要的摘要",
        "",
        f"这个月这里留下了 {len(items)} 条记忆：{overview}。",
        "",
        "## 记忆清单",
        "",
    ]
    for row, micro in zip(items, micros):
        title = ms.one_line(str(row.get("title", ""))) or "未命名记忆"
        summary = ms.one_line(str(row.get("summary", ""))) or micro
        date = mn.date_part(row.get("date", "")) or mn.date_part(row.get("created_at", ""))
        tags = [tag.strip() for tag in str(row.get("tags", "")).split(",") if tag.strip()]
        status = str(row.get("status", "active") or "active")
        lines.append(f"- {_obsidian_link(str(row.get('path', '')), title)} — **{title}** · {date or '日期未知'}")
        lines.append(f"  - {summary}")
        meta_bits = [f"标签：{'、'.join(tags)}"] if tags else []
        if status and status != "active":
            meta_bits.append(f"状态：{status}")
        lines.append("  - " + " · ".join(meta_bits) + (" · " if meta_bits else "") + f"`{row.get('id', '')}`")
    return "\n".join(lines) + "\n"


def build_folder_index_state(
    root: Path, notes_by_id: dict[str, dict[str, Any]]
) -> tuple[dict[str, str], dict[str, str], list[str], list[str]]:
    """Compute desired monthly INDEX.md files, existing generated ones, changed and stale."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for note in notes_by_id.values():
        rel = str(note.get("rel", ""))
        parts = rel.split("/")
        if len(parts) >= 4 and MONTH_DIR_RE.fullmatch(parts[-2]):
            grouped.setdefault("/".join(parts[:-1]), []).append(note["row"])
    desired: dict[str, str] = {}
    for folder_rel, rows in sorted(grouped.items()):
        desired[f"{folder_rel}/{FOLDER_INDEX_NAME}"] = render_month_index(root, folder_rel, rows)
    existing: dict[str, str] = {}
    archive = root / "archive"
    if archive.is_dir():
        for path in archive.rglob(FOLDER_INDEX_NAME):
            if path.resolve() == (root / INDEX_REL).resolve() or not MONTH_DIR_RE.fullmatch(path.parent.name):
                continue
            try:
                text = ms.read_text(path)
            except (OSError, ValueError):
                continue
            if FOLDER_INDEX_MARKER in text:
                existing[ms.relative_to_root(path, root)] = normalize_text(text)
    changed = sorted(rel for rel, text in desired.items() if normalize_text(text) != existing.get(rel, ""))
    stale = sorted(rel for rel in existing if rel not in desired)
    return desired, existing, changed, stale


def refresh_month_index(root: Path, month_dir: Path) -> str:
    """immediately rebuild one month folder's INDEX.md (caller holds archive.lock)."""
    target_dir = Path(month_dir).resolve()
    if not target_dir.is_relative_to((root / "archive").resolve()) or not MONTH_DIR_RE.fullmatch(target_dir.name):
        raise SyncError(f"not an archive month folder: {target_dir}")
    rows: list[dict[str, Any]] = []
    for path in sorted(target_dir.glob("*.md")):
        if path.name == FOLDER_INDEX_NAME or not path.is_file():
            continue
        text = ms.read_text(path)
        meta, body = ms.parse_frontmatter(text)
        title = ms.one_line(str(meta.get("title", ""))) or first_h1(body) or path.stem
        summary = ms.one_line(str(meta.get("summary", ""))) or ms.one_line(ms.make_summary(body), ms.MAX_SUMMARY_CHARS)
        created_at = str(meta.get("created_at", "") or "")
        date = str(meta.get("date", "") or "") or mn.date_part(created_at)
        rows.append(
            {
                "id": str(meta.get("id", "")),
                "title": title,
                "domain": str(meta.get("domain", "")),
                "subdomain": str(meta.get("subdomain", "")),
                "tags": ",".join(ms.normalize_tag_list(meta.get("tags"))),
                "summary": summary,
                "path": ms.relative_to_root(path, root),
                "created_at": created_at,
                "date": date,
                "status": str(meta.get("status", "active") or "active"),
            }
        )
    folder_rel = ms.relative_to_root(target_dir, root)
    index_path = target_dir / FOLDER_INDEX_NAME
    if not rows:
        if index_path.exists() and FOLDER_INDEX_MARKER in ms.read_text(index_path):
            index_path.unlink()
        return ""
    ms.atomic_write_text(index_path, render_month_index(root, folder_rel, rows))
    return ms.relative_to_root(index_path, root)


def build_state(root: Path) -> dict[str, Any]:
    """Compute the desired notes/INDEX/manifest without writing anything."""
    index_path = root / INDEX_REL
    if not index_path.exists():
        raise SyncError(f"{INDEX_REL} is missing; restore it from backups/kb_sync instead of rebuilding blindly")
    index_text = ms.read_text(index_path)
    old_rows = ms.parse_index_table(index_text, COLUMNS)
    row_by_id = {row["id"]: row for row in old_rows if row.get("id")}
    row_by_path = {row["path"]: row for row in old_rows if row.get("path")}
    manifest = load_manifest(root)
    old_manifest: dict[str, Any] = manifest.get("notes", {})

    paths = discover_notes(root)
    scanned: list[dict[str, Any]] = []
    for path in paths:
        try:
            original = ms.read_text(path)
        except (OSError, ValueError) as exc:
            raise SyncError(f"cannot read note {path}: {exc}") from exc
        raw_lines, body = split_frontmatter(original)
        meta = parse_fields(raw_lines) if raw_lines is not None else {}
        rel = ms.relative_to_root(path, root)
        scanned.append(
            {
                "path": path,
                "rel": rel,
                "text": normalize_text(original),
                "raw_lines": raw_lines,
                "body": body,
                "meta": meta,
                "body_hash": body_hash_of(body),
            }
        )

    direct_ids: set[str] = set()
    unknown: list[dict[str, Any]] = []
    for note in scanned:
        raw_id = note["meta"].get("id")
        candidate = ms.one_line(str(raw_id), 80) if raw_id is not None else ""
        if candidate:
            note["id"] = candidate
            note["id_source"] = "frontmatter"
            direct_ids.add(candidate)
            continue
        old_paths = {item.get("path") for item in old_manifest.values() if isinstance(item, dict)}
        adopted = ""
        for old_id, item in old_manifest.items():
            if isinstance(item, dict) and item.get("path") == note["rel"] and old_id not in direct_ids:
                adopted = old_id
                break
        if not adopted and note["rel"] in row_by_path:
            row_id = row_by_path[note["rel"]]["id"]
            if row_id and row_id not in direct_ids:
                adopted = row_id
        if adopted:
            note["id"] = adopted
            note["id_source"] = "manifest_or_index"
            direct_ids.add(adopted)
        else:
            unknown.append(note)
            _ = old_paths  # documentation aid; rename matching uses body hashes below

    # Rename detection: an id known to the manifest/index disappeared from its
    # old path, and a new note without id has the same body hash.
    present_paths = {note["rel"] for note in scanned}
    known_ids = set(old_manifest) | set(row_by_id)
    absent: dict[str, list[str]] = {}
    for old_id in sorted(known_ids - direct_ids):
        item = old_manifest.get(old_id)
        old_path = item.get("path") if isinstance(item, dict) else None
        if old_path is None and old_id in row_by_id:
            old_path = row_by_id[old_id].get("path")
        if old_path and old_path not in present_paths:
            old_hash = item.get("body_sha256") if isinstance(item, dict) else None
            if old_hash:
                absent.setdefault(old_hash, []).append(old_id)
    for note in unknown:
        candidates = absent.get(note["body_hash"], [])
        if candidates:
            adopted = candidates.pop(0)
            note["id"] = adopted
            note["id_source"] = "rename"
            direct_ids.add(adopted)
        else:
            digest = hashlib.sha256(note["rel"].encode("utf-8")).hexdigest()
            new_id = f"kb-{digest[:12]}"
            counter = 2
            while new_id in direct_ids or new_id in known_ids:
                new_id = f"kb-{digest[:12]}-{counter}"
                counter += 1
            note["id"] = new_id
            note["id_source"] = "generated"
            direct_ids.add(new_id)

    notes_by_id: dict[str, dict[str, Any]] = {}
    duplicates: dict[str, list[str]] = {}
    for note in scanned:
        note_id = note["id"]
        if note_id in notes_by_id:
            duplicates.setdefault(note_id, [notes_by_id[note_id]["rel"]]).append(note["rel"])
            continue
        notes_by_id[note_id] = note
    if duplicates:
        detail = "; ".join(f"{k}: {', '.join(v)}" for k, v in sorted(duplicates.items()))
        raise SyncError(f"duplicate archive ids (fix frontmatter id values first): {detail}")

    changed_notes: list[dict[str, Any]] = []
    new_manifest: dict[str, Any] = {}
    for note_id, note in notes_by_id.items():
        meta = note["meta"]
        rel = note["rel"]
        old_row = row_by_id.get(note_id) or row_by_path.get(rel)
        old_meta = old_manifest.get(note_id) if isinstance(old_manifest.get(note_id), dict) else None

        title = ms.one_line(str(meta.get("title", "")).strip(), ms.MAX_TITLE_CHARS)
        if not title:
            title = ms.one_line(first_h1(note["body"]) or note["path"].stem, ms.MAX_TITLE_CHARS)

        raw_domain = meta.get("domain")
        if raw_domain is None or not str(raw_domain).strip():
            inferred_domain, inferred_sub = infer_taxonomy(rel)
            domain, subdomain = inferred_domain, inferred_sub
        else:
            domain = ms._sanitize_domain(str(raw_domain), "inbox")
            if domain in {"unknown", "misc", "other", "inbox"}:
                domain, subdomain = "inbox", "unsorted"
            else:
                subdomain = ms._sanitize_domain(str(meta.get("subdomain", "")), "unsorted")

        tags = ms.normalize_tag_list(meta.get("tags"))

        created_at = str(meta.get("created_at", "")).strip()
        if not created_at or ms.parse_iso_datetime(created_at) is None:
            created_at = ""
            if old_row and old_row.get("created_at") and ms.parse_iso_datetime(old_row["created_at"]):
                created_at = old_row["created_at"]
            elif old_meta and old_meta.get("created_at"):
                created_at = str(old_meta["created_at"])
            else:
                created_at = file_created_iso(note["path"])

        raw_status = str(meta.get("status", "")).strip().lower()
        status = raw_status if raw_status in {"active", "archived", "superseded"} else "active"
        if raw_status == "missing":
            status = "active"  # the file exists again / exists now

        auto_summary = ms.one_line(ms.make_summary(note["body"]), ms.MAX_SUMMARY_CHARS)
        meta_summary = str(meta.get("summary", "")).strip()
        if not meta_summary:
            summary, summary_auto = auto_summary, True
        else:
            summary = ms.one_line(meta_summary, ms.MAX_SUMMARY_CHARS)
            if old_meta is None:
                summary_auto = summary == auto_summary
            elif old_meta.get("summary_auto") and summary == str(old_meta.get("summary", "")):
                if old_meta.get("body_sha256") != note["body_hash"]:
                    summary = auto_summary
                summary_auto = True
            else:
                summary_auto = False

        created_date = mn.date_part(created_at) or mn.date_part(ms.now_iso())
        managed = {
            "id": note_id,
            "title": title,
            "domain": domain,
            "subdomain": subdomain,
            "date": created_date,
            "tags": tags,
            "summary": summary,
            "created_at": created_at,
            "status": status,
        }
        rendered = render_note(managed, note["raw_lines"], note["body"])
        note["rendered"] = rendered
        note["changed"] = rendered != note["text"]
        note["id_source"] = note.get("id_source", "frontmatter")
        if note["changed"]:
            changed_notes.append(note)
        row = {
            "id": managed["id"],
            "title": managed["title"],
            "domain": managed["domain"],
            "subdomain": managed["subdomain"],
            "tags": ",".join(tags),
            "summary": managed["summary"],
            "path": rel,
            "created_at": managed["created_at"],
            "status": managed["status"],
        }
        note["row"] = row
        new_manifest[note_id] = {
            "path": rel,
            "body_sha256": note["body_hash"],
            "summary": summary,
            "summary_auto": summary_auto,
            "created_at": created_at,
            "updated_at": ms.now_iso(),
        }

    ordered_ids: list[str] = []
    seen: set[str] = set()
    for row in old_rows:
        row_id = row.get("id", "")
        if row_id in notes_by_id and row_id not in seen:
            ordered_ids.append(row_id)
            seen.add(row_id)
    fresh = [note_id for note_id in notes_by_id if note_id not in seen]
    fresh.sort(key=lambda item: (str(notes_by_id[item]["row"]["created_at"]), item))
    ordered_ids.extend(fresh)
    rows = [notes_by_id[note_id]["row"] for note_id in ordered_ids]
    lines = ["| " + " | ".join(ms.one_line(row[col]) for col in COLUMNS) + " |" for row in rows]
    desired_index = ms.ARCHIVE_INDEX_HEADER + ("\n".join(lines) + "\n" if lines else "")
    index_changed = desired_index != normalize_text(index_text)

    # 月文件夹索引：由同一份 notes 派生的“摘要的摘要”，随 notes/frontmatter 一起生成与落盘。
    folder_indexes, folder_existing, folder_changed, folder_removed = build_folder_index_state(root, notes_by_id)

    old_ids = set(row_by_id)
    new_ids = set(notes_by_id)
    path_changed = sorted(
        note_id
        for note_id in new_ids & old_ids
        if row_by_id[note_id].get("path") != notes_by_id[note_id]["rel"]
    )
    old_manifest_cmp = {
        key: {k: v for k, v in item.items() if k != "updated_at"}
        for key, item in old_manifest.items()
        if isinstance(item, dict)
    }
    new_manifest_cmp = {
        key: {k: v for k, v in item.items() if k != "updated_at"} for key, item in new_manifest.items()
    }
    manifest_changed = old_manifest_cmp != new_manifest_cmp or "notes" not in manifest

    return {
        "root": root,
        "index_path": index_path,
        "old_index_text": normalize_text(index_text),
        "desired_index": desired_index,
        "index_changed": index_changed,
        "folder_indexes": folder_indexes,
        "folder_indexes_existing": folder_existing,
        "folder_indexes_changed": folder_changed,
        "folder_indexes_removed": folder_removed,
        "notes": notes_by_id,
        "changed_notes": changed_notes,
        "new_manifest": new_manifest,
        "old_manifest": old_manifest,
        "manifest_changed": manifest_changed,
        "summary": {
            "notes": len(notes_by_id),
            "index_rows_before": len(old_rows),
            "index_rows_after": len(rows),
            "rows_added": len(new_ids - old_ids),
            "rows_removed": len(old_ids - new_ids),
            "rows_updated": sum(
                1
                for row in old_rows
                if row.get("id") in notes_by_id
                and any(
                    ms.one_line(row.get(col, "")) != ms.one_line(str(notes_by_id[row["id"]]["row"][col]))
                    for col in COLUMNS
                )
            ),
            "paths_changed": path_changed,
            "frontmatter_updated": len(changed_notes),
            "frontmatter_would_update": sorted(note["rel"] for note in changed_notes),
            "folder_indexes": len(folder_indexes),
            "folder_indexes_changed": folder_changed,
            "folder_indexes_removed": folder_removed,
        },
    }


def describe_state(state: dict[str, Any]) -> str:
    info = state["summary"]
    lines = [
        f"notes={info['notes']} index_rows={info['index_rows_before']}->{info['index_rows_after']} "
        f"added={info['rows_added']} removed={info['rows_removed']} updated_rows={info['rows_updated']}",
        f"frontmatter_to_update={info['frontmatter_updated']} "
        f"index_changed={state['index_changed']} manifest_changed={state['manifest_changed']}",
        f"folder_indexes={info['folder_indexes']} changed={len(info['folder_indexes_changed'])} removed={len(info['folder_indexes_removed'])}",
    ]
    if info["paths_changed"]:
        lines.append("paths_changed=" + ", ".join(info["paths_changed"]))
    return "\n".join(lines)


def backup_current(root: Path, state: dict[str, Any]) -> Path | None:
    """Back up every file that --apply is about to change. Returns backup dir."""
    notes = state["changed_notes"]
    folder_dirty = state.get("folder_indexes_changed", []) + state.get("folder_indexes_removed", [])
    if not notes and not state["index_changed"] and not state["manifest_changed"] and not folder_dirty:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    backup_dir = root / BACKUP_REL / stamp
    if state["index_changed"]:
        target = backup_dir / "INDEX.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(state["index_path"], target)
    manifest_path = root / MANIFEST_REL
    if state["manifest_changed"] and manifest_path.exists():
        target = backup_dir / "manifest.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(manifest_path, target)
    for note in notes:
        target = backup_dir / "notes" / note["rel"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(note["path"], target)
        # The regenerated frontmatter goes alongside the original as a preview.
    for rel in folder_dirty:
        source = root / rel
        if source.is_file():
            target = backup_dir / "folder_indexes" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    return backup_dir


def apply_state(state: dict[str, Any]) -> dict[str, Any]:
    root = state["root"]
    backup_dir = backup_current(root, state)
    for note in state["changed_notes"]:
        ms.atomic_write_text(note["path"], note["rendered"])
    if state["index_changed"]:
        ms.atomic_write_text(state["index_path"], state["desired_index"])
    for rel in state.get("folder_indexes_changed", []):
        target = (root / rel).resolve()
        if not target.is_relative_to((root / "archive").resolve()):
            raise SyncError(f"folder index outside archive: {rel}")
        ms.atomic_write_text(target, state["folder_indexes"][rel])
    for rel in state.get("folder_indexes_removed", []):
        target = (root / rel).resolve()
        if target.is_relative_to((root / "archive").resolve()) and target.name == FOLDER_INDEX_NAME and target.is_file():
            target.unlink()
    if (
        state["manifest_changed"]
        or state["index_changed"]
        or state["changed_notes"]
        or state.get("folder_indexes_changed")
        or state.get("folder_indexes_removed")
    ):
        manifest = {
            "version": 1,
            "updated_at": ms.now_iso(),
            "notes": state["new_manifest"],
        }
        ms.atomic_write_text(
            root / MANIFEST_REL,
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        )
    return {"backup_dir": str(backup_dir) if backup_dir else None}


def prune_backups(root: Path, keep: int = 60) -> None:
    backup_root = root / BACKUP_REL
    if not backup_root.is_dir():
        return
    dirs = sorted(p for p in backup_root.iterdir() if p.is_dir())
    for old in dirs[:-keep] if len(dirs) > keep else []:
        try:
            shutil.rmtree(old)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Full-text search (reads current notes directly; no index wait)
# ---------------------------------------------------------------------------


def _retrieval() -> Any:
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    import retrieval  # type: ignore[import-not-found]

    return retrieval


def search_terms(query: str) -> list[str]:
    """Backward-compatible helper: analysed retrieval terms, strongest first."""
    return _retrieval().query_terms(query)


def make_snippet(text: str, terms: list[str], width: int = 90) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    if not flat:
        return ""
    low = flat.casefold()
    positions = []
    for term in terms:
        if len(term) < 2 and term.isascii():
            continue
        idx = low.find(term.casefold())
        if idx >= 0:
            positions.append(idx)
    start = max(0, (min(positions) if positions else 0) - 30)
    end = min(len(flat), start + width)
    return ("…" if start > 0 else "") + flat[start:end] + ("…" if end < len(flat) else "")


def fulltext_search(root: Path, query: str, limit: int, tag: str = "") -> list[dict[str, Any]]:
    query = query.strip()
    if not query:
        raise SyncError("search query is empty")
    limit = max(1, min(int(limit), MAX_ROWS_IN_JSON))
    wanted_tags = {item.casefold() for item in ms.normalize_tag_list(tag)}
    retrieval = _retrieval()
    documents = []
    for path in discover_notes(root):
        cached = None
        signature: tuple[int, int] | None = None
        try:
            stat = path.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
            cached = _FULLTEXT_CACHE.get(str(path))
            if cached is not None and cached[0] == signature and cached[1] == str(root):
                documents.append(cached[2])
                continue
            text = ms.read_text(path)
        except (OSError, ValueError):
            continue
        raw_lines, body = split_frontmatter(text)
        meta = parse_fields(raw_lines) if raw_lines is not None else {}
        rel = ms.relative_to_root(path, root)
        title = ms.one_line(str(meta.get("title", "")).strip()) or ms.one_line(
            first_h1(body) or path.stem
        )
        tags = ms.normalize_tag_list(meta.get("tags"))
        plain_body = ms.strip_markdown(body)
        raw_summary = meta.get("summary", "")
        summary = " ".join(str(item) for item in raw_summary) if isinstance(raw_summary, list) else str(raw_summary or "")
        domain = str(meta.get("domain", ""))
        subdomain = str(meta.get("subdomain", ""))
        fields = {
            "title": title,
            "tags": " ".join(tags),
            "summary": summary,
            "body": plain_body,
            "taxonomy": f"{domain} {subdomain}",
        }
        payload = {
            "id": str(meta.get("id", "")),
            "title": title,
            "domain": domain,
            "subdomain": subdomain,
            "tags": tags,
            "status": str(meta.get("status", "active")),
            "path": rel,
        }
        document = retrieval.index_document(rel, fields, payload=payload)
        if signature is not None:
            if len(_FULLTEXT_CACHE) > 20000:
                _FULLTEXT_CACHE.clear()
            _FULLTEXT_CACHE[str(path)] = (signature, str(root), document)
        documents.append(document)

    if wanted_tags:
        documents = [
            document
            for document in documents
            if any(str(item).casefold() in wanted_tags for item in document.payload.get("tags", []))
        ]
    results: list[dict[str, Any]] = []
    for hit in retrieval.rank_documents(documents, query)[:limit]:
        item = dict(hit["payload"])
        item["score"] = hit["score"]
        item["coverage"] = hit.get("coverage", 0.0)
        item["matched_terms"] = hit["matched_terms"]
        item["matched_in"] = hit["matched_in"]
        item["snippet"] = hit["snippet"] or ms.one_line(str(item.get("title", "")), 120)
        results.append(item)
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Obsidian <-> DSH memory archive sync & search")
    parser.add_argument("--root", default=str(ROOT_DEFAULT), help="memory-system root (vault root)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write changes (default: dry-run)")
    mode.add_argument("--check", action="store_true", help="exit 1 when drift is detected, 0 when in sync")
    mode.add_argument("--search", metavar="QUERY", help="full-text search over archive note bodies")
    parser.add_argument("--limit", type=int, default=8, help="max search results (default 8)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--show-diff", action="store_true", help="show INDEX.md diff for sync runs")
    parser.add_argument("--quiet", action="store_true", help="only print errors (and nothing on a clean --apply)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        print(f"kb_sync: error: root not found: {root}", file=sys.stderr)
        return 2
    try:
        if args.search is not None:
            hits = fulltext_search(root, args.search, args.limit)
            if args.json:
                print(json.dumps({"ok": True, "query": args.search, "count": len(hits), "results": hits}, ensure_ascii=False, indent=2))
                return 0
            if not hits:
                print(f"没有找到包含 “{args.search}” 的归档笔记。")
                return 1 if args.check else 0
            for index, hit in enumerate(hits, 1):
                print(
                    f"{index}. [{hit['score']}] {hit['title']}  ({hit['domain']}/{hit['subdomain']}, {hit['status']})\n"
                    f"   {hit['path']}\n   {hit['snippet']}"
                )
            return 0

        if args.apply:
            with contextlib.ExitStack() as stack:
                stack.enter_context(ms.file_lock(root / ".locks" / "kb_sync.lock"))
                stack.enter_context(ms.file_lock(root / ".locks" / "archive.lock"))
                state = build_state(root)
                backup = apply_state(state)
                prune_backups(root)
            if args.json:
                payload = {"ok": True, **state["summary"], **backup}
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            elif not args.quiet:
                print(describe_state(state))
                if backup["backup_dir"]:
                    print(f"backup={backup['backup_dir']}")
            return 0

        state = build_state(root)
        drift = bool(
            state["index_changed"]
            or state["changed_notes"]
            or state["manifest_changed"]
            or state.get("folder_indexes_changed")
            or state.get("folder_indexes_removed")
        )
        if args.json:
            payload = {"ok": True, "mode": "check" if args.check else "dry-run", "drift": drift, **state["summary"]}
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif not args.quiet:
            print(describe_state(state))
            if state["summary"]["frontmatter_would_update"]:
                print("would_update_frontmatter:")
                for rel in state["summary"]["frontmatter_would_update"]:
                    print(f"  - {rel}")
            if args.show_diff and state["index_changed"]:
                diff = difflib.unified_diff(
                    state["old_index_text"].splitlines(),
                    state["desired_index"].splitlines(),
                    fromfile="INDEX.md (current)",
                    tofile="INDEX.md (desired)",
                    lineterm="",
                )
                print("\n".join(diff))
        if args.check:
            return 1 if drift else 0
        return 0
    except ms.LockTimeout as exc:
        print(f"kb_sync: error: {exc}", file=sys.stderr)
        return 2
    except (SyncError, OSError, ValueError) as exc:
        print(f"kb_sync: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
