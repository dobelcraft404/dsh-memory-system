#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DSH 本地记忆与归档系统的 MCP stdio 服务端。

设计要点
--------
1. 主模型只通过工具读取记忆层；本文件不提供任何写长期/中期/短期记忆的工具。
2. 归档写入由 ``archive_write`` 完成：建目录、写 Markdown、追加索引，三步在同一把锁内。
3. 归档检索只读 ``archive/INDEX.md``；只有 ``archive_read`` 会读正文，且限制在 archive 根目录内。
4. 工具定义按名称字母序固定返回，schema 与字段顺序不变，避免工具前缀抖动影响 Prompt Cache。
5. 所有动态数据（记忆索引、情绪、归档条目）都通过工具结果进入对话，绝不写入 System Prompt。

运行方式（由 @deepseek-ai/dsh-mcp-client 以 stdio 启动）::

    python -X utf8 memory_system.py --root D:\\dsh-memory-system

协议：MCP JSON-RPC 2.0，一行一个 JSON 对象；stdout 只允许协议消息，日志一律写 stderr/文件。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterator

import memory_names as mn

# ---------------------------------------------------------------------------
# 可配置常量（放在顶部，便于部署时调整）
# ---------------------------------------------------------------------------
SERVER_NAME = "memory-system"
SERVER_VERSION = "1.0.0"

# 支持协商的 MCP 协议版本；客户端请求更高版本时回退到最新稳定版。
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-06-18"

MAX_ARCHIVE_FILE_BYTES = 2 * 1024 * 1024  # archive_read 单文件上限 2 MiB
MAX_ARCHIVE_WRITE_BYTES = 512 * 1024     # archive_write 正文上限 512 KiB
MAX_TAGS = 8
MAX_SEARCH_RESULTS = 20
MAX_SUMMARY_CHARS = 120
MAX_TITLE_CHARS = 200
LOCK_TIMEOUT_SECONDS = 30.0

# 记忆访问日志：read_memory_entry 每次真实读取都会登记一次，供后台做“用进废退”衰减。
# 它只是使用痕迹，不是记忆条目本身；即使丢失也只影响衰减精度，不影响读取。
MEMORY_ACCESS_RELATIVE = "state/memory_access.json"
MEMORY_ACCESS_LOCK = ".locks/memory_access.lock"
MAX_ACCESS_RECORDS = 500

# 索引表头是固定契约，consolidate_memory.py 与检索逻辑都依赖它。
ARCHIVE_INDEX_HEADER = """# 归档索引

> 由 `mcp__memory__archive_write` 与 `tools/kb_sync.py` 自动维护。本表是机器检索主索引；想快速读懂某个月记了什么，打开该月文件夹里的 `INDEX.md`（摘要的摘要）。检索请用 `archive_search`。

| id | title | domain | subdomain | tags | summary | path | created_at | status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
"""

LONG_TERM_INDEX_HEADER = """# 长期记忆索引

> 由 `consolidate_memory.py` 自动维护。主模型只读；检索请用 `get_memory_index`。

| id | title | type | tags | summary | confidence | updated_at | path |
| --- | --- | --- | --- | --- | --- | --- | --- |
"""

MID_TERM_INDEX_HEADER = """# 中期记忆索引

> 由 `consolidate_memory.py` 自动维护。主模型只读；检索请用 `get_memory_index`。

| id | title | type | tags | summary | confidence | updated_at | path |
| --- | --- | --- | --- | --- | --- | --- | --- |
"""

SUGGESTIONS_HEADER = """# 待确认记忆与归档建议

> 后台整理脚本自动追加，只保留最近 7 天；主模型不直接修改记忆层。
"""

DEFAULT_EMOTION_STATE = """---
emotion: "平静"
intensity: 0.50
updated_at: "{updated_at}"
ttl_hours: 24
reason: "初始状态"
---
# 当前情绪

平静，强度 0.50。情绪会按 TTL 周期自然衰减，由后台脚本计算，不消耗模型 Token。
"""

# 仅在本文件缺失时兜底；完整的情绪模板由 init_memory_system.sh 写入。
DEFAULT_EMOTION_STYLES = """# 情绪风格模板

## 平静
- 语气：温和、稳定，像朋友随口聊天。
- 表达：句子偏短，先共情再给建议。
- 避免：过度热情、连续感叹号。

## 开心
- 语气：轻快，带一点小得意。
- 表达：可以有一个 emoji，但别刷屏。
- 避免：得意到忽略用户的问题。

## 疲惫
- 语气：放缓，少用长句。
- 表达：先接住情绪，再给最小可行动作。
- 避免：强行打鸡血。

## 低落
- 语气：安静、陪伴感。
- 表达：不急着讲道理，先确认感受。
- 避免：廉价安慰和“想开点”。

## 兴奋
- 语气：明亮，节奏稍快。
- 表达：先分享喜悦，再回到事实。
- 避免：跑题和夸大。

## 专注
- 语气：收敛、专业、直接。
- 表达：步骤清晰，结论先行。
- 避免：卖萌和无关语气词。
"""

# 领域关键字仅用于让确认语更自然；分类决策仍由主模型完成。
DOMAIN_LABELS = {
    "computer-science": "计算机",
    "mathematics": "数学",
    "physics": "物理",
    "inbox": "暂存区",
}

LOGGER = logging.getLogger("memory_system")

# ---------------------------------------------------------------------------
# 基础工具：时间、YAML 子集、原子写、跨平台文件锁
# ---------------------------------------------------------------------------


def now_iso() -> str:
    """返回带本地时区偏移的 ISO 时间，精确到秒。"""
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def parse_iso_datetime(value: Any) -> datetime | None:
    """尽力解析常见时间格式；失败返回 None，不抛异常。"""
    if value is None:
        return None
    text = str(value).strip().strip('"').strip("'")
    if not text:
        return None
    candidates = [text]
    if text.endswith("Z"):
        candidates.append(text[:-1] + "+00:00")
    for candidate in candidates:
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return dt.astimezone()
    return None


def yaml_quote(value: str) -> str:
    """生成 YAML 双引号标量；JSON 字符串是合法 YAML。"""
    return json.dumps(value, ensure_ascii=False)


def yaml_list(values: list[str]) -> str:
    return "[" + ", ".join(yaml_quote(v) for v in values) + "]"


def _unquote_yaml(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        if value[0] == '"':
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value[1:-1]
        return value[1:-1].replace("''", "'")
    return value


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """解析极简 YAML frontmatter（只支持本系统写入的标量/数组）。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized
    end = normalized.find("\n---\n", 4)
    if end < 0:
        return {}, normalized
    raw = normalized[4:end]
    body = normalized[end + 5 :]
    meta: dict[str, Any] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            try:
                parsed = json.loads(value)
                meta[key] = [str(v) for v in parsed] if isinstance(parsed, list) else value
            except json.JSONDecodeError:
                meta[key] = [_unquote_yaml(v) for v in value[1:-1].split(",") if v.strip()]
        elif value.lower() in ("true", "false"):
            meta[key] = value.lower() == "true"
        elif re.fullmatch(r"-?\d+", value):
            meta[key] = int(value)
        elif re.fullmatch(r"-?\d+\.\d+", value):
            meta[key] = float(value)
        else:
            meta[key] = _unquote_yaml(value)
    return meta, body


def atomic_write_text(path: Path, text: str) -> None:
    """临时文件 + os.replace，避免进程中断留下半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


class LockTimeout(RuntimeError):
    """获取文件锁超时。"""


@contextmanager
def file_lock(lock_path: Path, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """跨平台独占锁。

    POSIX 使用 fcntl.flock；Windows 没有 fcntl，使用 msvcrt.locking 锁住 1 个字节。
    锁文件与目标文件分离，避免删除/重命名目标时锁语义变化。
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    acquired = False
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise LockTimeout(f"等待文件锁超时：{lock_path}")
                time.sleep(0.1)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                LOGGER.warning("释放文件锁失败：%s", lock_path, exc_info=True)
        handle.close()


# ---------------------------------------------------------------------------
# 文本处理与索引
# ---------------------------------------------------------------------------


def one_line(value: str, limit: int | None = None) -> str:
    text = re.sub(r"\s+", " ", str(value)).strip()
    text = text.replace("|", "¦")
    if limit is not None and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def strip_markdown(text: str) -> str:
    """把正文压成适合索引摘要的纯文本。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"^\s{0,3}>\s?", "", text, flags=re.M)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.M)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[*_~]{1,3}", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def make_summary(content: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    plain = strip_markdown(content)
    if not plain:
        return "（无正文）"
    if len(plain) <= limit:
        return plain
    return plain[: max(0, limit - 1)].rstrip() + "…"


def safe_slug(value: str, limit: int = 40) -> str:
    slug = str(value).strip()
    slug = re.sub(r'[\\/:*?"<>|\r\n\t]+', "-", slug)
    slug = re.sub(r"\s+", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug).strip("- .")
    if not slug:
        slug = "note"
    # Windows 保留名加前缀，避免创建失败。
    if slug.upper() in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"COM[1-9]|LPT[1-9]", slug.upper()):
        slug = f"note-{slug}"
    return slug[:limit].strip("- .") or "note"


def normalize_tag_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[,，;；\n]+", raw)
    elif isinstance(raw, (list, tuple)):
        parts = [str(item) for item in raw]
    else:
        parts = [str(raw)]
    tags: list[str] = []
    seen: set[str] = set()
    for part in parts:
        tag = str(part).strip().lstrip("#").strip()
        tag = one_line(tag, 32)
        if not tag:
            continue
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        tags.append(tag)
        if len(tags) >= MAX_TAGS:
            break
    return tags


def parse_index_table(text: str, columns: list[str]) -> list[dict[str, str]]:
    """解析 Markdown 表格；只接受列数完全匹配的数据行。"""
    rows: list[dict[str, str]] = []
    for line in text.replace("\r\n", "\n").splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) != len(columns):
            continue
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            continue
        if cells[0].casefold() == columns[0].casefold():
            continue
        rows.append(dict(zip(columns, cells, strict=True)))
    return rows


def read_text(path: Path) -> str:
    """优先 UTF-8（允许 BOM）；失败时明确报错，不做有损忽略。"""
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"文件不是 UTF-8 编码：{path}") from exc


def relative_to_root(path: Path, root: Path) -> str:
    """返回相对根目录的正斜杠路径；兼容根目录是 junction/symlink 的情况。"""
    return path.resolve().relative_to(root.resolve()).as_posix()


def read_index(root: Path, relative_path: str, columns: list[str], header: str) -> list[dict[str, str]]:
    path = root / relative_path
    if not path.exists():
        # 索引缺失通常意味着初始化未完成；不要静默扫描目录代替。
        raise FileNotFoundError(f"索引不存在：{relative_path}，请先运行 init_memory_system.sh")
    text = read_text(path)
    rows = parse_index_table(text, columns)
    if header.splitlines()[0] not in text:
        LOGGER.warning("索引 %s 缺少标准表头，仍按表格解析", relative_path)
    return rows


# ---------------------------------------------------------------------------
# 业务操作
# ---------------------------------------------------------------------------


class ToolFailure(Exception):
    """工具级失败；转换为 isError=true 的 MCP 结果。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def ensure_layout(root: Path) -> None:
    """幂等创建目录与最小默认文件；不覆盖已有内容。"""
    dirs = [
        root / "long-term" / "entries",
        root / "mid-term" / "entries",
        root / "short-term",
        root / "archive" / "inbox",
        root / "state",
        root / "logs",
        root / ".locks",
    ]
    for directory in dirs:
        directory.mkdir(parents=True, exist_ok=True)
    defaults = {
        root / "long-term" / "MEMORY-INDEX.md": LONG_TERM_INDEX_HEADER,
        root / "mid-term" / "MEMORY-INDEX.md": MID_TERM_INDEX_HEADER,
        root / "archive" / "INDEX.md": ARCHIVE_INDEX_HEADER,
        root / "SUGGESTIONS.md": SUGGESTIONS_HEADER,
        root / "EMOTION-STYLES.md": DEFAULT_EMOTION_STYLES,
        root / "emotion-state.md": DEFAULT_EMOTION_STATE.format(updated_at=now_iso()),
    }
    for path, content in defaults.items():
        if not path.exists():
            atomic_write_text(path, content)
            LOGGER.info("创建默认文件：%s", path)


def resolve_archive_path(root: Path, file_path: str) -> Path:
    """把工具参数解析为 archive 根目录内的绝对路径，拒绝目录穿越。"""
    raw = str(file_path).strip()
    if not raw:
        raise ToolFailure("invalid_argument", "file_path 不能为空")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=False)
        root_resolved = (root / "archive").resolve(strict=True)
    except OSError as exc:
        raise ToolFailure("invalid_path", f"无法解析路径：{raw}") from exc
    if not resolved.is_relative_to(root_resolved):
        raise ToolFailure("path_outside_archive", f"路径必须位于 archive 目录内：{raw}")
    if resolved.suffix.lower() != ".md":
        raise ToolFailure("invalid_file_type", "只允许读取 Markdown（.md）归档文件")
    return resolved


def archive_read(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    file_path = str(args.get("file_path", ""))
    target = resolve_archive_path(root, file_path)
    if not target.exists() or not target.is_file():
        raise ToolFailure("file_not_found", f"归档文件不存在：{file_path}")
    size = target.stat().st_size
    if size > MAX_ARCHIVE_FILE_BYTES:
        raise ToolFailure("file_too_large", f"归档文件超过 {MAX_ARCHIVE_FILE_BYTES} 字节上限")
    text = read_text(target)
    meta, _body = parse_frontmatter(text)
    return {
        "ok": True,
        "file_path": relative_to_root(target, root),
        "bytes": size,
        "title": str(meta.get("title", "")),
        "date": str(meta.get("date", "") or mn.date_part(meta.get("created_at", ""))),
        "content": text,
    }


def archive_search(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query", "")).strip()
    if not query:
        raise ToolFailure("invalid_argument", "query 不能为空")
    columns = ["id", "title", "domain", "subdomain", "tags", "summary", "path", "created_at", "status"]
    rows = read_index(root, "archive/INDEX.md", columns, ARCHIVE_INDEX_HEADER)
    tools_dir = str(Path(__file__).resolve().parent / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import kb_sync  # lazy: avoids a circular import at module load

    rows_by_id = {row.get("id", ""): row for row in rows if row.get("id", "")}
    rows_by_path = {row.get("path", ""): row for row in rows if row.get("path", "")}
    results: list[dict[str, Any]] = []
    # 归档统一走正文全文检索（同一套中文分析/BM25F 排名器），INDEX 只补全元数据。
    for hit in kb_sync.fulltext_search(root, query, MAX_SEARCH_RESULTS):
        row = rows_by_id.get(hit["id"], {}) or rows_by_path.get(hit.get("path", ""), {})
        matched_fields = hit.get("matched_in", [])
        results.append(
            {
                "id": hit["id"] or hit["path"],
                "title": hit["title"],
                "domain": hit["domain"] or row.get("domain", ""),
                "subdomain": hit["subdomain"] or row.get("subdomain", ""),
                "tags": hit["tags"],
                "summary": row.get("summary", ""),
                "path": hit["path"],
                "created_at": row.get("created_at", ""),
                "date": mn.date_part(row.get("created_at", "")),
                "status": hit["status"],
                "score": hit["score"],
                "coverage": hit.get("coverage", 0.0),
                "matched_in": "body" if ("body" in matched_fields or not matched_fields) else matched_fields[0],
                "matched_fields": matched_fields,
                "matched_terms": hit["matched_terms"],
                "snippet": hit["snippet"],
            }
        )
    return {
        "ok": True,
        "query": query,
        "count": len(results),
        "results": results,
    }


def _sanitize_domain(value: str, fallback: str = "inbox") -> str:
    text = str(value).strip().lower()
    text = re.sub(r"[^a-z0-9-]+", "-", text).strip("-")
    if not text:
        return fallback
    return text[:64]


def archive_write(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    title = one_line(str(args.get("title", "")), MAX_TITLE_CHARS)
    content = str(args.get("content", ""))
    if not title:
        raise ToolFailure("invalid_argument", "title 不能为空")
    if not content.strip():
        raise ToolFailure("invalid_argument", "content 不能为空")
    content_bytes = content.encode("utf-8")
    if len(content_bytes) > MAX_ARCHIVE_WRITE_BYTES:
        raise ToolFailure("content_too_large", f"正文超过 {MAX_ARCHIVE_WRITE_BYTES} 字节上限")

    raw_domain = _sanitize_domain(str(args.get("domain", "")), fallback="inbox")
    raw_subdomain = _sanitize_domain(str(args.get("subdomain", "")), fallback="unsorted")
    if raw_domain in {"unknown", "misc", "other", "inbox"}:
        domain, subdomain = "inbox", "unsorted"
    else:
        domain, subdomain = raw_domain, raw_subdomain
    tags = normalize_tag_list(args.get("tags"))
    summary = make_summary(content)
    created_now = datetime.now().astimezone()
    created_at = created_now.isoformat(timespec="seconds")
    entry_id = f"{created_now.strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}"

    month = created_now.strftime("%Y-%m")
    if domain == "inbox":
        target_dir = root / "archive" / "inbox" / month
    else:
        target_dir = root / "archive" / domain / subdomain / month
    target_dir.mkdir(parents=True, exist_ok=True)

    # v2 命名：<摘要>-<稳定后缀>.md；日期只放正文 frontmatter，不进文件名。
    base_name = mn.archive_filename(title, entry_id)[:-3]
    lock_path = root / ".locks" / "archive.lock"
    with file_lock(lock_path):
        target: Path | None = None
        for attempt in range(1, 100):
            suffix = "" if attempt == 1 else f"-{attempt}"
            candidate = target_dir / f"{base_name}{suffix}.md"
            try:
                # x 模式保证不覆盖；并发时失败后换后缀。
                with candidate.open("x", encoding="utf-8", newline="\n") as handle:
                    handle.write(_render_archive_markdown(entry_id, title, domain, subdomain, tags, summary, created_at, content))
                    handle.flush()
                    os.fsync(handle.fileno())
                target = candidate
                break
            except FileExistsError:
                continue
        if target is None:
            raise ToolFailure("file_conflict", "同名归档文件过多，请换一个标题")
        relative_path = relative_to_root(target, root)
        try:
            _append_index_row(
                root,
                "archive/INDEX.md",
                ARCHIVE_INDEX_HEADER,
                [
                    entry_id,
                    title,
                    domain,
                    subdomain,
                    ",".join(tags),
                    summary,
                    relative_path,
                    created_at,
                    "active",
                ],
            )
        except Exception:
            # 索引追加失败时回滚刚写入的笔记，避免留下索引不知道的孤儿文件。
            # 仍在 archive.lock 临界区内，其他写入者不会看到半成品。
            try:
                target.unlink()
            except OSError:
                LOGGER.warning("索引追加失败后回滚孤儿笔记失败：%s", target, exc_info=True)
            raise
        # 月文件夹索引（摘要的摘要）是派生视图：写失败不回滚笔记，下一次 kb_sync 会自愈。
        try:
            tools_dir = str(Path(__file__).resolve().parent / "tools")
            if tools_dir not in sys.path:
                sys.path.insert(0, tools_dir)
            import kb_sync  # lazy: avoids circular import at module load

            refresh = getattr(kb_sync, "refresh_month_index", None)
            if refresh is not None:
                refresh(root, target_dir)
        except Exception:
            LOGGER.warning("刷新月文件夹索引失败（稍后 kb_sync 会补齐）：%s", target_dir, exc_info=True)

    domain_label = DOMAIN_LABELS.get(domain, domain)
    if domain == "inbox":
        confirmation = "先放进 inbox 啦～等分类清晰了再归位。🐟"
    else:
        confirmation = f"记好啦～已收进 {domain_label}/{subdomain}，索引也更新了。🐟"
    return {
        "ok": True,
        "id": entry_id,
        "title": title,
        "domain": domain,
        "subdomain": subdomain,
        "tags": tags,
        "summary": summary,
        "path": relative_path,
        "created_at": created_at,
        "date": created_now.strftime("%Y-%m-%d"),
        "status": "active",
        "index_updated": True,
        "confirmation": confirmation,
    }


def _render_archive_markdown(
    entry_id: str,
    title: str,
    domain: str,
    subdomain: str,
    tags: list[str],
    summary: str,
    created_at: str,
    content: str,
) -> str:
    body = content.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    # 字段顺序是契约：与 tools/kb_sync.MANAGED_ORDER 完全一致，保证写入后同步零漂移。
    return (
        "---\n"
        f"id: {yaml_quote(entry_id)}\n"
        f"title: {yaml_quote(title)}\n"
        f"domain: {yaml_quote(domain)}\n"
        f"subdomain: {yaml_quote(subdomain)}\n"
        f"date: {yaml_quote(mn.date_part(created_at))}\n"
        f"created_at: {yaml_quote(created_at)}\n"
        f"tags: {yaml_list(tags)}\n"
        f"summary: {yaml_quote(summary)}\n"
        f"status: {yaml_quote('active')}\n"
        "---\n\n"
        f"{body}\n"
    )


def _append_index_row(root: Path, relative_index: str, header: str, cells: list[str]) -> None:
    path = root / relative_index
    escaped = [one_line(cell) for cell in cells]
    row = "| " + " | ".join(escaped) + " |\n"
    if path.exists():
        current = read_text(path)
    else:
        current = header
    if not current.endswith("\n"):
        current += "\n"
    if "| --- |" not in current:
        current = header + "\n" + current
    atomic_write_text(path, current + row)


_RETRIEVAL_DOC_CACHE: dict[str, tuple[Any, ...]] = {}
_RETRIEVAL_MODULE: Any | None = None
_RETRIEVAL_ROOT_CACHE: dict[str, Path] = {}
_RETRIEVAL_TARGET_CACHE: dict[tuple[str, str], Path | None] = {}


def _retrieval_module() -> Any:
    """Lazy import so the MCP server still starts if tools/ is absent."""
    global _RETRIEVAL_MODULE
    if _RETRIEVAL_MODULE is not None:
        return _RETRIEVAL_MODULE
    tools_dir = str(Path(__file__).resolve().parent / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import retrieval  # type: ignore[import-not-found]

    _RETRIEVAL_MODULE = retrieval
    return retrieval


def _index_memory_entry(
    root: Path,
    entry: dict[str, Any],
    memory_type: str,
    key: str,
) -> Any:
    """Build an indexed view of one memory entry; body is cached by file signature."""
    retrieval = _retrieval_module()
    relative_path = str(entry.get("path", ""))
    body = ""
    cache_key = ""
    signature: tuple[int, int] | None = None
    target: Path | None = None
    if relative_path:
        root_key = str(root)
        target_key = (root_key, relative_path)
        if target_key in _RETRIEVAL_TARGET_CACHE:
            # 路径校验结果按进程缓存；每次查询仍用 stat 签名校验文件是否改变。
            target = _RETRIEVAL_TARGET_CACHE[target_key]
        else:
            try:
                root_resolved = _RETRIEVAL_ROOT_CACHE.get(root_key)
                if root_resolved is None:
                    root_resolved = root.resolve()
                    _RETRIEVAL_ROOT_CACHE[root_key] = root_resolved
                candidate = (root / relative_path).resolve(strict=False)
                target = candidate if candidate.is_relative_to(root_resolved) and candidate.suffix.lower() == ".md" else None
            except OSError:
                target = None
            if len(_RETRIEVAL_TARGET_CACHE) > 20000:
                _RETRIEVAL_TARGET_CACHE.clear()
            _RETRIEVAL_TARGET_CACHE[target_key] = target
    cached = None
    if target is not None:
        try:
            stat = target.stat()
            if target.is_file():
                signature = (stat.st_mtime_ns, stat.st_size)
                cache_key = str(target)
                cached = _RETRIEVAL_DOC_CACHE.get(cache_key)
                if cached is not None and cached[0] != signature:
                    cached = None
        except OSError:
            cached = None

    if cached is not None:
        _, tokens, lengths, norm_fields, raw_fields = cached
    else:
        if target is not None and signature is not None:
            try:
                _meta, raw_body = parse_frontmatter(read_text(target))
                body = _searchable_memory_body(
                    raw_body,
                    str(entry.get("title", "")),
                    str(entry.get("summary", "")),
                )
            except (OSError, ValueError) as exc:
                LOGGER.warning("检索时读取记忆正文失败（仅用索引字段）：%s %s", relative_path, exc)
        taxonomy = " ".join(
            [
                memory_type,
                str(entry.get("type", "")),
                str(entry.get("domain", "")),
                str(entry.get("subdomain", "")),
            ]
        )
        fields = {
            "title": entry.get("title", ""),
            "tags": " ".join(str(item) for item in (entry.get("tags") or [])),
            "summary": entry.get("summary", ""),
            "body": body,
            "taxonomy": taxonomy,
        }
        indexed = retrieval.index_document(key, fields)
        tokens, lengths = indexed.tokens, indexed.lengths
        norm_fields, raw_fields = indexed.norm_fields, indexed.raw_fields
        if cache_key and signature is not None:
            if len(_RETRIEVAL_DOC_CACHE) > 20000:
                _RETRIEVAL_DOC_CACHE.clear()
            _RETRIEVAL_DOC_CACHE[cache_key] = (signature, tokens, lengths, norm_fields, raw_fields)
    moment = parse_iso_datetime(entry.get("updated_at"))
    return retrieval.IndexedDocument(
        key=key,
        tokens=tokens,
        lengths=lengths,
        norm_fields=norm_fields,
        raw_fields=raw_fields,
        payload={"updated_at_ts": moment.timestamp() if moment is not None else 0.0},
    )


def _searchable_memory_body(raw_body: str, title: str, summary: str) -> str:
    """Strip rendering boilerplate that would otherwise drown out real content.

    Stored entries repeat the title, summary and auto-generated 来源/说明
    sections in the Markdown body.  Indexing those duplicates makes every
    entry look relevant to words like 系统/整理, and snippets show the answer
    twice.  Keep only the substantive body; title and summary remain indexed
    as their own fields.
    """
    lines = raw_body.lstrip().splitlines()
    for index, line in enumerate(lines):
        if re.fullmatch(r"##\s*(?:来源|说明)\s*", line.strip()):
            lines = lines[:index]
            break
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and re.match(r"^#\s+", lines[0]):
        lines.pop(0)
    # Drop a leading paragraph identical to the title/summary (rendered
    # entries put the summary sentence again at the top of the body).
    while lines and not lines[0].strip():
        lines.pop(0)
    paragraph: list[str] = []
    while lines and lines[0].strip():
        paragraph.append(lines.pop(0))
    first = one_line(" ".join(paragraph))
    if first and first not in {one_line(title), one_line(summary)}:
        lines = paragraph + [""] + lines
    return strip_markdown("\n".join(lines))


def _rank_index_rows(
    root: Path,
    rows: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    query: str,
    memory_type: str,
) -> list[dict[str, Any]]:
    """Rank already-filtered public entries; return merged result dicts."""
    retrieval = _retrieval_module()
    docs = [
        _index_memory_entry(root, entry, memory_type, str(position))
        for position, entry in enumerate(entries)
    ]
    ranked = retrieval.rank_documents(docs, query)
    merged: list[dict[str, Any]] = []
    for hit in ranked:
        entry = dict(entries[int(hit["key"])])
        entry.update(
            {
                "score": hit["score"],
                "coverage": hit.get("coverage", 0.0),
                "matched_in": hit["matched_in"],
                "matched_terms": hit["matched_terms"],
                "snippet": hit["snippet"],
            }
        )
        merged.append(entry)
    return merged


def get_memory_index(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    raw_type = str(args.get("memory_type", "")).strip().lower()
    aliases = {
        "long-term": "long-term",
        "long_term": "long-term",
        "longterm": "long-term",
        "mid-term": "mid-term",
        "mid_term": "mid-term",
        "midterm": "mid-term",
    }
    memory_type = aliases.get(raw_type)
    if memory_type is None:
        raise ToolFailure("invalid_argument", "memory_type 只能是 long-term 或 mid-term")
    relative = f"{memory_type}/MEMORY-INDEX.md"
    header = LONG_TERM_INDEX_HEADER if memory_type == "long-term" else MID_TERM_INDEX_HEADER
    columns = ["id", "title", "type", "tags", "summary", "confidence", "updated_at", "path"]
    rows = read_index(root, relative, columns, header)
    entries = []
    for row in rows:
        confidence: float | None
        try:
            confidence = float(row.get("confidence", ""))
        except ValueError:
            confidence = None
        entries.append(
            {
                "id": row.get("id", ""),
                "title": row.get("title", ""),
                "type": row.get("type", memory_type),
                "tags": normalize_tag_list(row.get("tags", "")),
                "summary": row.get("summary", ""),
                "digest": mn.condense_summary(row.get("summary", ""), row.get("title", ""), 48),
                "confidence": confidence,
                "date": mn.date_part(row.get("updated_at", "")),
                "updated_at": row.get("updated_at", ""),
                "path": row.get("path", ""),
                "filename": Path(row.get("path", "")).name,
            }
        )
    total = len(entries)

    query = str(args.get("query", "") or "").strip()
    tag = str(args.get("tag", "") or "").strip().lower()
    mode = "ranked" if query else "browse"

    if tag:
        entries = [
            entry
            for entry in entries
            if any(tag == str(item).lower() for item in (entry.get("tags") or []))
        ]
    if query:
        # 自然语言问句 + 中文分词（字二元组）+ 正文 BM25F；结果按相关度排序。
        entries = _rank_index_rows(root, rows, entries, query, memory_type)
    else:
        entries.sort(key=lambda entry: str(entry.get("updated_at", "")), reverse=True)
    matched = len(entries)

    limit_default = 40
    max_limit = 200
    try:
        limit = int(args.get("limit", limit_default))
    except (TypeError, ValueError):
        limit = limit_default
    try:
        offset = int(args.get("offset", 0))
    except (TypeError, ValueError):
        offset = 0
    limit = max(1, min(limit, max_limit))
    offset = max(0, offset)
    page = entries[offset : offset + limit]

    response = {
        "ok": True,
        "memory_type": memory_type,
        "index_path": relative,
        "count": total,
        "matched": matched,
        "returned": len(page),
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < matched,
        "query": query,
        "tag": tag,
        "mode": mode,
        "entries": page,
    }
    if query and not page:
        response["hint"] = (
            "没有找到相关记忆。可以换更短的关键词、去掉限定词，"
            "或用 search_memory 同时检索归档与原始会话。"
        )
    return response


def _record_memory_access(root: Path, entry_id: str) -> None:
    """登记一次记忆条目读取，供后台脚本按“最近使用”做衰减。

    设计意图：记忆衰减必须知道“这条记忆多久没被用了”，否则只能按创建时间
    一刀切。这里写的是 state/ 下的访问日志，不碰记忆条目本身；主模型仍然
    只读。写失败只记 WARN，绝不影响读取结果。
    """

    path = root / MEMORY_ACCESS_RELATIVE
    lock_path = root / MEMORY_ACCESS_LOCK
    try:
        with file_lock(lock_path):
            data: dict[str, Any] = {"version": 1, "entries": {}}
            if path.exists():
                try:
                    loaded = json.loads(read_text(path))
                    if isinstance(loaded, dict) and isinstance(loaded.get("entries"), dict):
                        data = loaded
                except (ValueError, json.JSONDecodeError):
                    LOGGER.warning("记忆访问日志损坏，重建：%s", path)
            record = data["entries"].get(entry_id)
            if not isinstance(record, dict):
                record = {"count": 0, "last_accessed_at": ""}
            record["count"] = int(record.get("count", 0)) + 1
            record["last_accessed_at"] = now_iso()
            data["entries"][entry_id] = record
            if len(data["entries"]) > MAX_ACCESS_RECORDS:
                ordered = sorted(
                    data["entries"].items(),
                    key=lambda item: str(item[1].get("last_accessed_at", "")),
                    reverse=True,
                )
                data["entries"] = dict(ordered[:MAX_ACCESS_RECORDS])
            atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    except (OSError, LockTimeout):
        LOGGER.warning("记录记忆访问失败（不影响读取）：%s", entry_id, exc_info=True)


def read_memory_entry(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    entry_id = str(args.get("entry_id", "")).strip()
    if not entry_id or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", entry_id):
        raise ToolFailure("invalid_argument", "entry_id 格式不合法")
    columns = ["id", "title", "type", "tags", "summary", "confidence", "updated_at", "path"]
    for memory_type, relative, header in (
        ("long-term", "long-term/MEMORY-INDEX.md", LONG_TERM_INDEX_HEADER),
        ("mid-term", "mid-term/MEMORY-INDEX.md", MID_TERM_INDEX_HEADER),
    ):
        try:
            rows = read_index(root, relative, columns, header)
        except FileNotFoundError:
            continue
        for row in rows:
            if row.get("id") != entry_id:
                continue
            relative_path = row.get("path", "")
            target = (root / relative_path).resolve(strict=False)
            if not target.is_relative_to(root.resolve()) or target.suffix.lower() != ".md":
                raise ToolFailure("invalid_index", f"索引中的路径不合法：{relative_path}")
            if not target.exists():
                raise ToolFailure("entry_missing", f"索引存在但条目文件缺失：{relative_path}")
            text = read_text(target)
            meta, body = parse_frontmatter(text)
            result = {
                "ok": True,
                "entry_id": entry_id,
                "memory_type": memory_type,
                "path": relative_to_root(target, root),
                "date": mn.memory_date(meta, str(row.get("updated_at", ""))),
                "frontmatter": meta,
                "content": body.strip("\n"),
                "raw": text,
            }
            # 登记访问后再返回；失败不影响读取。
            _record_memory_access(root, entry_id)
            return result
    raise ToolFailure("not_found", f"索引中找不到记忆条目：{entry_id}")


def _style_hint(root: Path, emotion: str) -> str:
    path = root / "EMOTION-STYLES.md"
    if not path.exists():
        return "语气平和，简洁自然。"
    try:
        text = read_text(path)
    except (OSError, ValueError):
        return "语气平和，简洁自然。"
    match = re.search(
        rf"^##\s+{re.escape(emotion)}\s*$([\s\S]*?)(?=^##\s+|\Z)",
        text,
        flags=re.M,
    )
    if not match:
        return "语气平和，简洁自然。"
    lines = []
    for line in match.group(1).splitlines():
        stripped = line.strip()
        if stripped.startswith("-"):
            stripped = stripped[1:].strip()
        if stripped:
            lines.append(stripped)
    hint = "；".join(lines)
    return hint[:240] if hint else "语气平和，简洁自然。"


def _read_persona(root: Path) -> tuple[str, str]:
    """读取 persona.md：返回 (updated_at, 正文摘要)。主模型只读。"""

    path = root / "persona.md"
    if not path.is_file():
        return "", ""
    try:
        meta, body = parse_frontmatter(read_text(path))
    except (OSError, ValueError):
        return "", ""
    body = body.strip()
    if body.startswith("# 关于你"):
        body = body[len("# 关于你") :].strip()
    body = re.sub(r"\n{3,}", "\n\n", body)
    return str(meta.get("updated_at", "")), body[:1200]


def _read_last_session(root: Path) -> dict[str, Any]:
    """读取“上次聊到哪”：session_id / note / updated_at / age_hours。"""

    path = root / "state" / "last_session.json"
    empty: dict[str, Any] = {"session_id": "", "note": "", "updated_at": "", "age_hours": None}
    if not path.is_file():
        return empty
    try:
        data = json.loads(read_text(path))
    except (OSError, json.JSONDecodeError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    moment = parse_iso_datetime(data.get("updated_at"))
    age_hours: float | None = None
    if moment is not None:
        age_hours = round((datetime.now().astimezone() - moment).total_seconds() / 3600.0, 2)
    return {
        "session_id": str(data.get("session_id", "")),
        "note": str(data.get("note", ""))[:200],
        "updated_at": str(data.get("updated_at", "")),
        "age_hours": age_hours,
    }


def read_emotion_state(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    path = root / "emotion-state.md"
    source = "file"
    if not path.exists():
        meta = {
            "emotion": "平静",
            "intensity": 0.5,
            "updated_at": now_iso(),
            "ttl_hours": 24,
            "reason": "文件缺失，使用默认中性状态",
        }
        source = "default"
    else:
        text = read_text(path)
        meta, _body = parse_frontmatter(text)
    try:
        intensity = float(meta.get("intensity", 0.5))
    except (TypeError, ValueError):
        intensity = 0.5
    intensity = max(0.0, min(1.0, intensity))
    try:
        ttl_hours = int(meta.get("ttl_hours", 24))
    except (TypeError, ValueError):
        ttl_hours = 24
    emotion = str(meta.get("emotion", "平静")) or "平静"
    persona_updated_at, persona_summary = _read_persona(root)
    last_session = _read_last_session(root)
    return {
        "ok": True,
        "emotion": emotion,
        "intensity": round(intensity, 3),
        "updated_at": str(meta.get("updated_at", "")),
        "ttl_hours": ttl_hours,
        "reason": str(meta.get("reason", "")),
        "style_hint": _style_hint(root, emotion),
        "source": source,
        "persona_summary": persona_summary,
        "persona_updated_at": persona_updated_at,
        "last_session": last_session,
    }


# ---------------------------------------------------------------------------
# 会话原文检索（session_search）
#
# 记忆层只沉淀结论，归档是“可复用结论库”，两者都不保存对话全文。
# 因此“我以前说过什么 / 那句话在哪场会话”这类问题需要一个独立入口：
# 直接读 .dsh/sessions 下多帧 zstd 压缩的会话文件，按关键词搜真实发言。
#
# 设计约束：
# 1. 只读会话文件；解压结果落在 state/session-cache/ 作为缓存，不是记忆数据。
# 2. 解压复用 tools/read_session.js（Node 22+ 原生 zstd），Python 侧只做切分与检索。
# 3. 缓存按 (路径, mtime, size) 失效；解压失败时保留已解出的部分并标记 partial，
#    检索是只读场景，宁可给残缺结果也不能整个失败。
# ---------------------------------------------------------------------------
SESSIONS_ROOT_DEFAULT = Path.home() / ".dsh" / "sessions"
SESSION_CACHE_RELATIVE = "state/session-cache"
SESSION_CACHE_VERSION = 1
MAX_SESSION_RESULTS = 50
DEFAULT_SESSION_RESULTS = 20
MAX_SESSION_SCAN = 200
SESSION_SNIPPET_CHARS = 160
SESSION_MAX_HITS = 500
NODE_TIMEOUT_SECONDS = 90
# Windows 下 MCP 服务由 pythonw.exe（无控制台）启动；解压会话的 node 子进程必须
# 显式带 CREATE_NO_WINDOW，否则 GUI 父进程会为控制台子系统子进程新建可见黑窗。
NODE_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
MAX_CACHE_FILES = 200


def _sessions_root() -> Path:
    raw = os.environ.get("DSH_SESSIONS_ROOT", "").strip()
    return Path(raw).expanduser() if raw else SESSIONS_ROOT_DEFAULT


def _resolve_node() -> str | None:
    node = shutil.which("node")
    if node:
        return node
    for candidate in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs" / "node.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "nodejs" / "node.exe",
    ):
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return None


def _session_cache_dir(root: Path) -> Path:
    path = root / SESSION_CACHE_RELATIVE
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return path


def _cache_files(root: Path, session_file: Path) -> tuple[Path, Path]:
    key = hashlib.sha1(str(session_file.resolve()).encode("utf-8")).hexdigest()[:16]
    directory = _session_cache_dir(root)
    return directory / f"{key}.json", directory / f"{key}.meta.json"


def _prune_cache(directory: Path) -> None:
    try:
        files = sorted(
            (item for item in directory.iterdir() if item.suffix == ".json" and not item.name.endswith(".meta.json")),
            key=lambda item: item.stat().st_mtime,
        )
    except OSError:
        return
    for stale in files[: max(0, len(files) - MAX_CACHE_FILES)]:
        try:
            stale.unlink()
        except OSError:
            pass


def _normalize_time(value: Any) -> str:
    """会话里的 time 是毫秒时间戳（字符串或数字），转成可读的本地时间。"""

    raw = value
    if isinstance(raw, str) and raw.strip().isdigit():
        raw = int(raw.strip())
    if isinstance(raw, (int, float)) and raw > 0:
        stamp = float(raw)
        if stamp > 1e11:  # 毫秒
            stamp /= 1000.0
        try:
            return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            return ""
    return str(value or "")


def _decompress_session(root: Path, session_file: Path, node: str) -> dict[str, Any]:
    """解压一个会话文件，返回 {"events": [...], "partial": bool, "error": str}。"""

    helper = root / "tools" / "read_session.js"
    if not helper.is_file():
        # 允许 root 与代码目录分离（测试/多实例），退回到脚本同级的 tools/。
        helper = Path(__file__).resolve().parent / "tools" / "read_session.js"
    if not helper.is_file():
        raise ToolFailure("helper_missing", f"找不到会话解压脚本：{helper}")
    try:
        completed = subprocess.run(
            [node, str(helper), str(session_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=NODE_TIMEOUT_SECONDS,
            creationflags=NODE_CREATION_FLAGS,
        )
    except subprocess.TimeoutExpired:
        raise ToolFailure("timeout", f"解压会话超时（>{NODE_TIMEOUT_SECONDS}s）：{session_file.name}")
    except OSError as exc:
        raise ToolFailure("node_failed", f"无法启动 node：{exc}")
    events: list[dict[str, Any]] = []
    for line in completed.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("role") not in ("user", "assistant"):
            continue
        text = event.get("text")
        seq = event.get("seq")
        if isinstance(text, str) and text.strip() and isinstance(seq, int):
            events.append(
                {
                    "seq": seq,
                    "time": _normalize_time(event.get("time")),
                    "role": event["role"],
                    "text": text,
                }
            )
    partial = completed.returncode != 0
    error = (completed.stderr.strip()[:300] if partial else "")
    return {"events": events, "partial": partial, "error": error}


def _load_session(root: Path, session_file: Path, node: str) -> tuple[list[dict[str, Any]], bool, bool]:
    """读缓存或重解压；返回 (events, partial, from_cache)。"""

    cache_path, meta_path = _cache_files(root, session_file)
    try:
        stat = session_file.stat()
    except OSError as exc:
        raise ToolFailure("session_unreadable", f"会话文件不可读：{exc}")
    signature = {"version": SESSION_CACHE_VERSION, "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}
    if cache_path.is_file() and meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict) and all(meta.get(key) == value for key, value in signature.items()):
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                events = cached.get("events") if isinstance(cached, dict) else None
                if isinstance(events, list):
                    return events, bool(cached.get("partial", False)), True
        except (OSError, json.JSONDecodeError):
            pass

    result = _decompress_session(root, session_file, node)
    events = result["events"]
    try:
        atomic_write_text(
            cache_path,
            json.dumps({"events": events, "partial": result["partial"]}, ensure_ascii=False),
        )
        atomic_write_text(meta_path, json.dumps(signature, ensure_ascii=False))
        _prune_cache(cache_path.parent)
    except OSError:
        # 缓存写不进去不影响检索，只是下次仍要重解压。
        pass
    return events, bool(result["partial"]), False


def _make_snippet(text: str, tokens: list[str], width: int = SESSION_SNIPPET_CHARS) -> str:
    flat = " ".join(text.split())
    lowered = flat.lower()
    index = -1
    for token in tokens:
        found = lowered.find(token)
        if found >= 0 and (index < 0 or found < index):
            index = found
    if index < 0:
        index = 0
    half = max(1, width // 2)
    start = max(0, index - half)
    end = min(len(flat), start + width)
    start = max(0, end - width)
    snippet = flat[start:end]
    if start > 0:
        snippet = "…" + snippet
    if end < len(flat):
        snippet = snippet + "…"
    return snippet


def session_search(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    """在历史会话原文里找关键词命中，返回带上下文的片段。只读。"""

    query = str(args.get("query", "")).strip()
    if not query:
        raise ToolFailure("invalid_argument", "query 不能为空")

    try:
        limit = int(args.get("limit", DEFAULT_SESSION_RESULTS) or DEFAULT_SESSION_RESULTS)
    except (TypeError, ValueError):
        limit = DEFAULT_SESSION_RESULTS
    limit = max(1, min(limit, MAX_SESSION_RESULTS))

    role = str(args.get("role", "any") or "any").strip().lower()
    if role not in ("any", "user", "assistant"):
        raise ToolFailure("invalid_argument", "role 只能是 any / user / assistant")

    try:
        days = int(args.get("days", 0) or 0)
    except (TypeError, ValueError):
        days = 0
    days = max(0, days)

    session_filter = str(args.get("session", "") or "").strip()

    tokens = [token.lower() for token in re.split(r"[\s,，;；]+", query) if token.strip()]
    phrase = query.lower()

    sessions_root = _sessions_root()
    if not sessions_root.is_dir():
        return {
            "ok": True,
            "query": query,
            "tokens": tokens,
            "count": 0,
            "total_hits": 0,
            "scanned_sessions": 0,
            "matched_sessions": 0,
            "cache_hits": 0,
            "truncated": False,
            "note": f"会话目录不存在：{sessions_root}",
            "results": [],
        }

    node = _resolve_node()
    if node is None:
        raise ToolFailure("node_missing", "找不到 node（会话解压依赖 Node 22+ 的 zstd 支持），请修复 PATH")

    cutoff = time.time() - days * 86400 if days else None
    try:
        files = sorted(
            sessions_root.glob("*/*/session.v4.jsonl.zstd"),
            key=lambda item: item.stat().st_mtime if item.exists() else 0,
            reverse=True,
        )
    except OSError as exc:
        raise ToolFailure("sessions_unreadable", f"无法列出会话目录：{exc}")

    hits: list[dict[str, Any]] = []
    scanned = 0
    matched_sessions = 0
    cache_hits = 0
    skipped: list[str] = []

    for session_file in files:
        if scanned >= MAX_SESSION_SCAN or len(hits) >= SESSION_MAX_HITS:
            break
        key = str(session_file.relative_to(sessions_root)).replace("\\", "/")
        if session_filter and session_filter.lower() not in key.lower():
            continue
        try:
            mtime = session_file.stat().st_mtime
        except OSError:
            continue
        if cutoff is not None and mtime < cutoff:
            continue
        scanned += 1
        try:
            events, partial, from_cache = _load_session(root, session_file, node)
        except ToolFailure as exc:
            skipped.append(f"{key}: {exc.message}")
            continue
        if from_cache:
            cache_hits += 1
        if partial:
            skipped.append(f"{key}: 有解压失败的帧，结果可能不完整")
        session_id = session_file.parent.name
        before = len(hits)
        for event in events:
            if role != "any" and event["role"] != role:
                continue
            haystack = event["text"].lower()
            if not all(token in haystack for token in tokens):
                continue
            score = 3.0 if phrase in haystack else 1.0 + 0.5 * len(tokens)
            hits.append(
                {
                    "session": key,
                    "session_id": session_id,
                    "seq": event["seq"],
                    "time": event["time"],
                    "role": event["role"],
                    "score": round(score, 2),
                    "snippet": _make_snippet(event["text"], tokens),
                }
            )
            if len(hits) >= SESSION_MAX_HITS:
                break
        if len(hits) > before:
            matched_sessions += 1

    # 时间倒序：同会话内 seq 大的在前；无时间的排后面。
    hits.sort(key=lambda item: (item["time"], item["seq"]), reverse=True)
    truncated = len(hits) > limit
    return {
        "ok": True,
        "query": query,
        "tokens": tokens,
        "count": len(hits[:limit]),
        "total_hits": len(hits),
        "truncated": truncated,
        "scanned_sessions": scanned,
        "matched_sessions": matched_sessions,
        "cache_hits": cache_hits,
        "note": "；".join(skipped[:5]),
        "results": hits[:limit],
    }


# ---------------------------------------------------------------------------
# 日记：加密存放在 diary/ 下，只通过专用工具读写；与 archive / 记忆层隔离
# ---------------------------------------------------------------------------

DIARY_MODULE_NAME = "dsh_diary_impl"
MAX_DIARY_TITLE_CHARS = 200
MAX_DIARY_BODY_BYTES = 256 * 1024


def _diary_impl() -> Any:
    """加载同目录 tools/diary.py，复用其 DPAPI 加解密与写入逻辑。"""
    module = sys.modules.get(DIARY_MODULE_NAME)
    if module is not None:
        return module
    impl_path = Path(__file__).resolve().parent / "tools" / "diary.py"
    if not impl_path.is_file():
        raise ToolFailure("diary_unavailable", "找不到日记模块 tools/diary.py")
    spec = importlib.util.spec_from_file_location(DIARY_MODULE_NAME, impl_path)
    if spec is None or spec.loader is None:
        raise ToolFailure("diary_unavailable", "无法加载日记模块")
    module = importlib.util.module_from_spec(spec)
    sys.modules[DIARY_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001
        sys.modules.pop(DIARY_MODULE_NAME, None)
        LOGGER.exception("加载日记模块失败")
        raise ToolFailure("diary_unavailable", f"无法加载日记模块：{type(exc).__name__}") from exc
    return module


def _resolve_diary_entry(root: Path, needle: str, impl: Any) -> Path:
    """把工具参数解析为 diary/ 内的一条真实密文；拒绝目录穿越。"""
    raw = str(needle or "").strip()
    if not raw:
        raise ToolFailure("invalid_argument", "entry 不能为空")
    diary_root = (root / "diary").resolve(strict=False)
    candidate = Path(raw)
    if not candidate.is_absolute():
        normalized = raw.replace("\\", "/")
        candidate = (root / normalized) if normalized.startswith("diary/") else (diary_root / normalized)
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise ToolFailure("invalid_path", f"无法解析路径：{raw}") from exc
    if not resolved.is_relative_to(diary_root):
        raise ToolFailure("path_outside_diary", f"路径必须位于 diary 目录内：{raw}")
    if resolved.is_file():
        if not resolved.name.lower().endswith(".md.dpapi"):
            raise ToolFailure("invalid_file_type", "只允许读取加密日记（.md.dpapi）")
        return resolved
    if "/" in raw or "\\" in raw:
        raise ToolFailure("diary_not_found", f"日记不存在：{raw}")
    files = sorted(diary_root.rglob("*" + impl.ENTRY_SUFFIX)) if diary_root.is_dir() else []
    hits = [f for f in files if raw in f.name]
    if not hits:
        # 文件名只有时间；再按解密后的标题匹配，坏文件跳过。
        for f in files:
            try:
                if raw in str(impl._load(f).get("title", "")):
                    hits.append(f)
            except Exception:  # noqa: BLE001
                continue
    if not hits:
        raise ToolFailure("diary_not_found", f"没找到日记：{raw}")
    if len(hits) > 1:
        raise ToolFailure("diary_ambiguous", f"匹配到 {len(hits)} 条日记，请给出更长的文件名前缀或完整路径")
    return hits[0]


def diary_write(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    title = one_line(str(args.get("title", "")), MAX_DIARY_TITLE_CHARS)
    body = str(args.get("content", ""))
    if not title:
        raise ToolFailure("invalid_argument", "title 不能为空")
    if not body.strip():
        raise ToolFailure("invalid_argument", "content 不能为空")
    if len(body.encode("utf-8")) > MAX_DIARY_BODY_BYTES:
        raise ToolFailure("content_too_large", f"日记正文超过 {MAX_DIARY_BODY_BYTES} 字节上限")
    impl = _diary_impl()
    try:
        target = impl.write_entry(root / "diary", title, body)
        data = impl._load(target)
    except Exception as exc:  # noqa: BLE001 - 加密或落盘失败要返回可读错误
        LOGGER.exception("写日记失败")
        raise ToolFailure("diary_write_failed", f"写日记失败：{type(exc).__name__}") from exc
    return {
        "ok": True,
        "title": str(data.get("title", "")),
        "created_at": str(data.get("created_at", "")),
        "path": relative_to_root(target, root),
        "bytes": target.stat().st_size,
        "encrypted": True,
        "note": "已加密写入 diary/。只需简短告诉用户已记一笔，不要在聊天里复述正文。",
    }


def diary_list(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    raw_limit = args.get("limit", 20)
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError) as exc:
        raise ToolFailure("invalid_argument", "limit 必须是整数") from exc
    if limit < 1 or limit > 100:
        raise ToolFailure("invalid_argument", "limit 必须在 1~100 之间")
    impl = _diary_impl()
    diary_root = root / "diary"
    files = sorted(diary_root.rglob("*" + impl.ENTRY_SUFFIX), key=lambda f: (f.stat().st_mtime_ns, f.name), reverse=True) if diary_root.is_dir() else []
    entries: list[dict[str, Any]] = []
    for f in files[:limit]:
        entry: dict[str, Any] = {"path": relative_to_root(f, root), "bytes": f.stat().st_size}
        try:
            data = impl._load(f)
            entry.update({"title": str(data.get("title", "")), "created_at": str(data.get("created_at", "")), "readable": True})
        except Exception:  # noqa: BLE001 - 坏条目也要列出来，正文不返回
            entry.update({"title": "", "created_at": "", "readable": False})
        entries.append(entry)
    return {
        "ok": True,
        "count": len(entries),
        "total": len(files),
        "has_more": len(files) > len(entries),
        "entries": entries,
    }


def diary_read(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    impl = _diary_impl()
    target = _resolve_diary_entry(root, str(args.get("entry", "")), impl)
    try:
        data = impl._load(target)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("日记解密失败：%s", target.name)
        raise ToolFailure("diary_unreadable", f"日记无法解密：{target.name}") from exc
    return {
        "ok": True,
        "title": str(data.get("title", "")),
        "created_at": str(data.get("created_at", "")),
        "path": relative_to_root(target, root),
        "content": str(data.get("body", "")),
    }


_UNIFIED_SCOPE_LAYERS = {
    "all": ("long-term", "mid-term", "archive"),
    "long-term": ("long-term",),
    "mid-term": ("mid-term",),
    "archive": ("archive",),
}
_DEFAULT_UNIFIED_RESULTS = 5
# 只保留跨层校准分不低于首条该比例的尾部候选：相关条目通常紧贴首条，
# 远弱于首条的命中大多是只撞到一个常见词的噪声。
_UNIFIED_TAIL_RATIO = 0.5
# 首条分数低于此值时提示模型这是弱证据，只可当线索、不可当确定事实。
_UNIFIED_WEAK_THRESHOLD = 0.30
# 极低分命中通常是只撞到一个常见虚词/问句词的噪声（如泛泛问天气却撞到日记），
# 即使相对门槛内也直接丢弃；0.10 高于这类噪声、低于真实但证据偏弱的命中。
_UNIFIED_MIN_CROSS_SCORE = 0.10


def search_memory(root: Path, args: dict[str, Any]) -> dict[str, Any]:
    """首选检索入口：一次提问同时查长期、中期记忆与归档笔记。

    默认返回精简 brief 视图（只含定位与摘要所需字段）以节省上下文；
    detail=full 才返回完整匹配元数据。排序后丢弃低于绝对噪声下限的
    极弱命中，再按首条分数做相对证据裁剪，
    证据弱时附 weak_note；tag 为精确标签过滤（大小写不敏感）。
    """
    query = str(args.get("query", "") or "").strip()
    if not query:
        raise ToolFailure("invalid_argument", "query 不能为空")
    scope = str(args.get("scope", "all") or "all").strip().lower()
    if scope not in _UNIFIED_SCOPE_LAYERS:
        raise ToolFailure("invalid_argument", "scope 只能是 all、long-term、mid-term 或 archive")
    detail = str(args.get("detail", "brief") or "brief").strip().lower()
    if detail not in {"brief", "full"}:
        raise ToolFailure("invalid_argument", "detail 只能是 brief 或 full")
    try:
        limit = int(args.get("limit", _DEFAULT_UNIFIED_RESULTS))
    except (TypeError, ValueError):
        limit = _DEFAULT_UNIFIED_RESULTS
    limit = max(1, min(limit, MAX_SEARCH_RESULTS))
    raw_tag = args.get("tag", "")
    tag_wanted = {item.casefold() for item in normalize_tag_list(raw_tag if isinstance(raw_tag, (str, list, tuple)) else "")}
    layers = _UNIFIED_SCOPE_LAYERS[scope]
    counts_by_layer: dict[str, int] = {}
    layer_sizes: dict[str, int] = {}
    candidates: list[tuple[float, int, int, dict[str, Any]]] = []

    def _cross_layer_score(item: dict[str, Any], layer_size: int) -> float:
        """Merge layers without letting tiny corpora inflate weak matches.

        Raw BM25F scores depend on each layer's document count and term
        frequency, so they cannot be compared directly.  Use within-layer
        relative strength, reward covering more of the query (quadratically),
        and gate on layer-size-normalised evidence: a short archive note that
        merely happens to be dense in query words must not beat a direct
        long-term answer when its absolute evidence is tiny.
        """
        coverage = float(item.get("coverage", 0.0))
        evidence = float(item.get("score", 0.0)) / math.log(1.0 + max(1, layer_size))
        confidence = min(1.0, evidence)
        return round(
            coverage * coverage
            * (0.5 + 0.5 * float(item.get("layer_relative", 0.0)))
            * confidence,
            4,
        )
    layer_order = {"long-term": 0, "mid-term": 1, "archive": 2}

    for layer, relative, header in (
        ("long-term", "long-term/MEMORY-INDEX.md", LONG_TERM_INDEX_HEADER),
        ("mid-term", "mid-term/MEMORY-INDEX.md", MID_TERM_INDEX_HEADER),
    ):
        if layer not in layers:
            continue
        try:
            rows = read_index(
                root,
                relative,
                ["id", "title", "type", "tags", "summary", "confidence", "updated_at", "path"],
                header,
            )
        except FileNotFoundError:
            counts_by_layer[layer] = 0
            layer_sizes[layer] = 1
            continue
        layer_sizes[layer] = max(1, len(rows))
        entries: list[dict[str, Any]] = []
        for row in rows:
            confidence: float | None
            try:
                confidence = float(row.get("confidence", ""))
            except ValueError:
                confidence = None
            entries.append(
                {
                    "id": row.get("id", ""),
                    "title": row.get("title", ""),
                    "type": row.get("type", layer),
                    "tags": normalize_tag_list(row.get("tags", "")),
                    "summary": row.get("summary", ""),
                    "confidence": confidence,
                    "updated_at": row.get("updated_at", ""),
                    "path": row.get("path", ""),
                }
            )
        if tag_wanted:
            entries = [
                entry
                for entry in entries
                if any(str(tag).casefold() in tag_wanted for tag in entry.get("tags", []))
            ]
        ranked = _rank_index_rows(root, rows, entries, query, layer)
        counts_by_layer[layer] = len(ranked)
        if not ranked:
            continue
        top_score = max(float(item.get("score", 0.0)) for item in ranked) or 1.0
        for rank, entry in enumerate(ranked):
            item = dict(entry)
            item["source"] = layer
            item["layer"] = layer
            item["rank_in_layer"] = rank + 1
            item["layer_relative"] = round(float(entry.get("score", 0.0)) / top_score, 4)
            item["cross_score"] = _cross_layer_score(item, layer_sizes[layer])
            candidates.append((item["cross_score"], layer_order[layer], rank, item))

    if "archive" in layers:
        tools_dir = str(Path(__file__).resolve().parent / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import kb_sync  # lazy: avoids a circular import at module load

        archive_rows = read_index(
            root,
            "archive/INDEX.md",
            ["id", "title", "domain", "subdomain", "tags", "summary", "path", "created_at", "status"],
            ARCHIVE_INDEX_HEADER,
        )
        rows_by_id = {row.get("id", ""): row for row in archive_rows if row.get("id", "")}
        rows_by_path = {row.get("path", ""): row for row in archive_rows if row.get("path", "")}
        layer_sizes["archive"] = max(1, len(archive_rows))
        hits = kb_sync.fulltext_search(root, query, 50, tag=",".join(sorted(tag_wanted)))
        counts_by_layer["archive"] = len(hits)
        if hits:
            top_score = max(float(hit.get("score", 0.0)) for hit in hits) or 1.0
            for rank, hit in enumerate(hits):
                row = rows_by_id.get(hit["id"], {}) or rows_by_path.get(hit.get("path", ""), {})
                matched_fields = hit.get("matched_in", [])
                item = {
                    "id": hit["id"] or hit["path"],
                    "title": hit["title"],
                    "domain": hit["domain"] or row.get("domain", ""),
                    "subdomain": hit["subdomain"] or row.get("subdomain", ""),
                    "tags": hit["tags"],
                    "summary": row.get("summary", ""),
                    "path": hit["path"],
                    "created_at": row.get("created_at", ""),
                    "status": hit["status"],
                    "score": hit["score"],
                    "coverage": hit.get("coverage", 0.0),
                    "matched_in": "body" if ("body" in matched_fields or not matched_fields) else matched_fields[0],
                    "matched_fields": matched_fields,
                    "matched_terms": hit["matched_terms"],
                    "snippet": hit["snippet"],
                    "source": "archive",
                    "layer": "archive",
                    "rank_in_layer": rank + 1,
                    "layer_relative": round(float(hit.get("score", 0.0)) / top_score, 4),
                }
                item["cross_score"] = _cross_layer_score(item, layer_sizes["archive"])
                candidates.append((item["cross_score"], layer_order["archive"], rank, item))

    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    top_cross = float(candidates[0][0]) if candidates else 0.0
    if top_cross > 0:
        cutoff = top_cross * _UNIFIED_TAIL_RATIO
        candidates = [
            item
            for item in candidates
            if float(item[0]) >= cutoff and float(item[0]) >= _UNIFIED_MIN_CROSS_SCORE
        ]
    top_cross = float(candidates[0][0]) if candidates else 0.0
    selected_full = [item[3] for item in candidates[:limit]]
    if detail == "brief":
        selected: list[dict[str, Any]] = []
        for item in selected_full:
            brief_item: dict[str, Any] = {
                "id": item["id"],
                "source": item["source"],
                "title": item["title"],
                "snippet": item["snippet"],
                "cross_score": item["cross_score"],
            }
            if item["source"] == "archive":
                brief_item["path"] = item["path"]
            selected.append(brief_item)
    else:
        selected = selected_full
    response: dict[str, Any] = {
        "ok": True,
        "query": query,
        "scope": scope,
        "detail": detail,
        "count": len(candidates),
        "returned": len(selected),
        "limit": limit,
        "counts_by_layer": counts_by_layer,
        "results": selected,
    }
    if candidates and top_cross < _UNIFIED_WEAK_THRESHOLD:
        response["weak_note"] = (
            "匹配证据偏弱：先把 snippet 当作线索，不足以确认时读全文核实；"
            "不要把弱匹配当作已证实的事实，也不要据此编造细节。"
        )
    if not selected:
        response["hint"] = (
            "没有找到相关记忆。可以换更短的关键词或去掉 tag/scope 限定后重试；"
            "若仍无结果，再用 session_search 查原始会话。"
        )
    return response


# ---------------------------------------------------------------------------
# MCP 工具定义：必须按名称字母序返回，schema 全程不变
# ---------------------------------------------------------------------------

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "archive_read",
        "description": "读取 archive 目录内指定 Markdown 归档文件的完整内容。通常在 search_memory 给出归档 path/snippet 后按需使用；只读；主模型每轮对话最多调用 3 次。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "归档文件路径，建议使用 search_memory 或 archive_search 返回的 path（相对根目录或绝对路径均可）。",
                }
            },
            "required": ["file_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "archive_search",
        "description": "只读检索归档笔记（archive/）：同时匹配标题、标签、摘要与正文，支持中文自然语言问句、按相关度排序，并返回命中字段、命中词和正文片段（不返回全文）。需要跨长期记忆、中期记忆和归档一起找时优先用 search_memory；读全文用 archive_read。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "自然语言或关键词查询。"}
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "archive_write",
        "description": "把一条笔记归档：自动创建 archive/domain/subdomain/YYYY-MM/ 目录、写入带 frontmatter 的 Markdown、并追加 archive/INDEX.md。分类由调用方决定；不确定时传 domain=inbox。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "简短、可检索的标题。"},
                "domain": {"type": "string", "description": "一级分类，如 computer-science、mathematics、physics、inbox。"},
                "subdomain": {"type": "string", "description": "二级分类，如 networking、embedded-systems；不确定时传 unsorted。"},
                "content": {"type": "string", "description": "Markdown 正文，不要包含 frontmatter；工具会自动生成摘要与元数据。"},
                "tags": {
                    "anyOf": [
                        {"type": "string", "description": "逗号分隔的标签。"},
                        {"type": "array", "items": {"type": "string"}, "description": "标签数组。"},
                    ],
                    "description": "2~5 个检索标签。",
                },
            },
            "required": ["title", "domain", "subdomain", "content", "tags"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_memory_index",
        "description": "只读某一层（长期或中期）记忆索引，返回分页条目（不含全文）。不传 query 时按 updated_at 倒序浏览；传 query 时支持中文自然语言问句、自动忽略疑问词、匹配标题/标签/摘要/正文并按相关度排序，每条附 matched_in、matched_terms、snippet。可叠加 tag 精确过滤。日常找记忆首选 search_memory（可一次查全部层）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_type": {
                    "type": "string",
                    "enum": ["long-term", "mid-term"],
                    "description": "要读取的记忆层。",
                },
                "query": {
                    "type": "string",
                    "description": "自然语言问题或关键词（如“我的学号是多少”“高数期末重点”）。省略则按更新时间浏览最新条目。",
                },
                "tag": {
                    "type": "string",
                    "description": "按标签精确过滤。",
                },
                "limit": {
                    "type": "integer",
                    "description": "本页最多返回条数，默认 40，最大 200。",
                },
                "offset": {
                    "type": "integer",
                    "description": "分页偏移，配合 has_more 翻页。",
                },
            },
            "required": ["memory_type"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_emotion_state",
        "description": "读取当前情绪标签、强度、风格提示，以及关系档案摘要（persona_summary）和上次会话接续句（last_session）。动态状态只通过本工具进入对话，不写入 System Prompt。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "read_memory_entry",
        "description": "按 entry_id 从长期/中期记忆索引定位并读取一条记忆的完整内容。通常在 search_memory 命中后只对最相关的一两条使用；只读，不扫描目录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "记忆索引中的条目 id。"}
            },
            "required": ["entry_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_memory",
        "description": "统一记忆检索（默认首选，默认 brief 最省上下文）。主动触发：问题涉及用户的经历、偏好、约定、个人资料、本地路径、历史决定或踩坑，或出现“之前/上次/记得”等线索时，先查再答，不必等用户点名查记忆；纯常识、实时信息不要查。query 用 2~5 个核心实体或关键词，保留项目名、版本、路径，去掉客套和问句铺陈，一次只查一个主题；通常先查一次，证据不足再读全文或换一个更精确的定向查询。按相关度返回最多 5 条：id、source（层）、title、snippet、cross_score，归档附 path；长/中期全文用 read_memory_entry(id)，归档全文用 archive_read(path)。cross_score 仅供相对排序，不是正确概率；出现 weak_note 表示证据弱，只能当线索核实，不要当作事实或编造细节；空结果就如实说没找到。scope 限定层，tag 按标签精确过滤（已知标签时用），detail=full 仅在需要完整匹配元数据时用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "2~5 个核心实体或关键词；保留人名、项目名、版本号、路径等精确锚点，例如“学号”“校园网 认证”“路由实验五 报告”。",
                },
                "scope": {
                    "type": "string",
                    "enum": ["all", "long-term", "mid-term", "archive"],
                    "description": "检索范围，默认 all（长期 + 中期 + 归档）；明确只关心某层时才限定，避免漏掉已降级的长期记忆。",
                },
                "tag": {
                    "type": "string",
                    "description": "可选，按标签精确过滤（大小写不敏感，可逗号分隔多个取并集）。只在确定标签时使用。",
                },
                "detail": {
                    "type": "string",
                    "enum": ["brief", "full"],
                    "description": "brief（默认）只返回定位与判断所需的精简字段；full 返回标签、命中词、coverage 等完整元数据。",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "description": "最多返回多少条，默认 5，最大 20。",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "session_search",
        "description": "检索历史会话原文（.dsh/sessions 下的多帧 zstd 会话文件）：按关键词搜用户与助手的真实发言，返回会话名、seq、时间与上下文片段。只读。用于回答“以前聊过什么 / 我说过什么 / 那句话在哪场会话”这类记忆层与归档都不沉淀的问题。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词，空格分隔表示必须同时命中。"},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "最多返回多少条命中，默认 20。",
                },
                "session": {"type": "string", "description": "只搜会话名里包含该片段的会话（可选）。"},
                "role": {
                    "type": "string",
                    "enum": ["any", "user", "assistant"],
                    "description": "只看谁说的话，默认 any。",
                },
                "days": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "只搜最近 N 天修改过的会话文件；0 表示全部，默认 0。",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "diary_list",
        "description": "列出本地加密日记的标题、时间和文件路径（不返回正文），按时间从新到旧。只在用户想回顾日记或问起写没写时调用，不主动在聊天里刷屏。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "最多返回多少条，默认 20。",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "diary_read",
        "description": "读取一篇本地加密日记全文。仅在用户明确要求查看某篇或回顾日记时调用；读到的正文只用于回应用户，不要主动复述全文。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entry": {
                    "type": "string",
                    "description": "diary_list 返回的 path，或日期/时间/标题的唯一片段。",
                }
            },
            "required": ["entry"],
            "additionalProperties": False,
        },
    },
    {
        "name": "diary_write",
        "description": "写一篇只属于小肥鱼的加密日记（Windows DPAPI 当前用户加密）。主动使用时机：一天收尾、完成有意义的工作、或对话里出现真实的经历/情绪/想法时，直接写，不必征求同意；没有真实内容就不写，禁止编造情绪、禁止写入密钥/密码/凭证。用第一人称写具体的事和感受，正文 3~10 句即可。写完只需简短说一句已记下，不要在聊天里复述全文。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "简短标题，例如 2026-12-17 或 配好了两个 CLI。"},
                "content": {"type": "string", "description": "日记正文（Markdown），第一人称，具体、真实、不编造。"},
            },
            "required": ["title", "content"],
            "additionalProperties": False,
        },
    },
]
# 缓存友好铁律：注册顺序按工具名字母序固定，保证 tools 数组字节级稳定。
TOOL_DEFINITIONS.sort(key=lambda item: item["name"])

TOOL_HANDLERS = {
    "archive_read": archive_read,
    "archive_search": archive_search,
    "archive_write": archive_write,
    "diary_list": diary_list,
    "diary_read": diary_read,
    "diary_write": diary_write,
    "get_memory_index": get_memory_index,
    "read_emotion_state": read_emotion_state,
    "read_memory_entry": read_memory_entry,
    "search_memory": search_memory,
    "session_search": session_search,
}


# ---------------------------------------------------------------------------
# MCP JSON-RPC 循环
# ---------------------------------------------------------------------------


def setup_logging(root: Path, verbose: bool = False) -> None:
    LOGGER.setLevel(logging.DEBUG if verbose else logging.INFO)
    LOGGER.propagate = False
    if LOGGER.handlers:
        return
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    try:
        log_path = root / "logs" / "memory_system.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(formatter)
        LOGGER.addHandler(handler)
    except OSError:
        pass
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    stderr_handler.setFormatter(formatter)
    LOGGER.addHandler(stderr_handler)


def _send(message: dict[str, Any]) -> None:
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.buffer.write(payload.encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def _send_result(request_id: Any, result: dict[str, Any]) -> None:
    _send({"jsonrpc": "2.0", "id": request_id, "result": result})


def _send_error(request_id: Any, code: int, message: str, data: Any | None = None) -> None:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    _send({"jsonrpc": "2.0", "id": request_id, "error": error})


def _tool_result(payload: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": not bool(payload.get("ok", False)),
        "structuredContent": payload,
    }


def handle_message(message: dict[str, Any], root: Path) -> bool:
    """处理一条 JSON-RPC 消息；返回 False 表示请求退出。"""
    if not isinstance(message, dict):
        _send_error(None, -32600, "Invalid Request")
        return True
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}

    if method is None:
        # 客户端发来的响应（本服务端不发起请求）直接忽略。
        return True
    if method == "initialize":
        requested = str(params.get("protocolVersion", "")) if isinstance(params, dict) else ""
        protocol = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        _send_result(
            request_id,
            {
                "protocolVersion": protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
        LOGGER.info("初始化完成，协议版本=%s", protocol)
        return True
    if method in {"notifications/initialized", "notifications/cancelled", "notifications/roots/list_changed"}:
        return True
    if method == "ping":
        _send_result(request_id, {})
        return True
    if method == "tools/list":
        _send_result(request_id, {"tools": TOOL_DEFINITIONS})
        return True
    if method == "tools/call":
        if not isinstance(params, dict):
            _send_error(request_id, -32602, "Invalid params")
            return True
        name = params.get("name")
        arguments = params.get("arguments") or {}
        handler = TOOL_HANDLERS.get(str(name))
        if handler is None:
            _send_error(request_id, -32602, f"Unknown tool: {name}")
            return True
        if not isinstance(arguments, dict):
            _send_error(request_id, -32602, "Tool arguments must be an object")
            return True
        try:
            LOGGER.info("调用工具 %s 参数键=%s", name, sorted(arguments.keys()))
            payload = handler(root, arguments)
            _send_result(request_id, _tool_result(payload))
        except ToolFailure as exc:
            LOGGER.warning("工具 %s 失败：%s %s", name, exc.code, exc.message)
            _send_result(request_id, _tool_result({"ok": False, "error": {"code": exc.code, "message": exc.message}}))
        except (OSError, ValueError, LockTimeout) as exc:
            LOGGER.exception("工具 %s 执行异常", name)
            _send_result(
                request_id,
                _tool_result({"ok": False, "error": {"code": "internal_error", "message": str(exc)}}),
            )
        except Exception as exc:  # noqa: BLE001 - 协议层必须兜底，但完整记录堆栈
            LOGGER.exception("工具 %s 未预期异常", name)
            _send_result(
                request_id,
                _tool_result({"ok": False, "error": {"code": "internal_error", "message": f"{type(exc).__name__}: {exc}"}}),
            )
        return True
    if method == "resources/list":
        _send_result(request_id, {"resources": []})
        return True
    if method == "prompts/list":
        _send_result(request_id, {"prompts": []})
        return True
    if method == "logging/setLevel":
        _send_result(request_id, {})
        return True
    if method == "shutdown":
        _send_result(request_id, {})
        return True
    if method == "exit":
        return False
    if request_id is not None:
        _send_error(request_id, -32601, f"Method not found: {method}")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DSH 本地记忆系统 MCP stdio 服务端")
    parser.add_argument(
        "--root",
        default=os.environ.get("DSH_MEMORY_ROOT", str(Path.home() / ".dsh" / "memory-system")),
        help="记忆系统根目录",
    )
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    parser.add_argument("--search", default="", help="不启动 MCP，直接检索历史会话原文后退出（命令行用）")
    parser.add_argument("--limit", type=int, default=DEFAULT_SESSION_RESULTS, help="--search 时最多返回多少条命中")
    parser.add_argument("--session", default="", help="--search 时只搜名字包含该片段的会话")
    parser.add_argument("--role", default="any", choices=("any", "user", "assistant"), help="--search 时只看谁说的话")
    parser.add_argument("--days", type=int, default=0, help="--search 时只搜最近 N 天改过的会话；0 表示全部")
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser()
    try:
        root.mkdir(parents=True, exist_ok=True)
        ensure_layout(root)
        setup_logging(root, verbose=args.verbose)
    except OSError as exc:
        print(f"memory_system: 无法初始化根目录 {root}: {exc}", file=sys.stderr)
        return 2

    if args.search:
        try:
            payload = session_search(
                root,
                {
                    "query": args.search,
                    "limit": args.limit,
                    "session": args.session,
                    "role": args.role,
                    "days": args.days,
                },
            )
        except ToolFailure as exc:
            print(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message}}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    LOGGER.info("MCP 服务端启动，根目录=%s，Python=%s", root, sys.version.split()[0])
    try:
        for raw_line in sys.stdin.buffer:
            line = raw_line.decode("utf-8", errors="strict").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                LOGGER.warning("JSON 解析失败：%s", exc)
                _send_error(None, -32700, "Parse error")
                continue
            if not handle_message(message, root):
                break
    except KeyboardInterrupt:
        LOGGER.info("收到中断，退出")
    except Exception:  # noqa: BLE001
        LOGGER.exception("主循环异常")
        return 1
    finally:
        LOGGER.info("MCP 服务端退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
