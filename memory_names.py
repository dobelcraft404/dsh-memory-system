#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""记忆文件命名与“摘要的摘要”生成（零依赖、可独立测试）。

命名契约（v2）::

    <可读摘要>.md                         # 可选，不带随机尾巴
    <可读摘要>-<稳定后缀>.md              # 系统统一采用：后缀来自稳定 id

* 日期不再编码进文件名；它固定保存在 frontmatter 的 ``date``（YYYY-MM-DD）
  以及 ``created_at``（含时区 ISO 时间）。``id`` 可以仍是时间形，但只是稳定主键。
* 显示名取记忆自身的摘要（archive 取 title，long/mid/short 优先取 summary），
  只做标点清理、首句截取和长度限制，不改写语义。
* 后缀由条目 id 确定，因此同一文件重复生成/崩溃重放路径稳定；也避免不同记忆
  有相同摘要时互相覆盖。
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

FILENAME_LABEL_LIMIT = 44
ARCHIVE_LABEL_LIMIT = 52
MAX_FILENAME_CHARS = 96

# 摘要/标题常见的结构化起始词：只去掉标签本身，保留后面的信息。
_LEADING_LABEL_RE = re.compile(
    r"^(?:(?:背景|目标|结论|做法|实际路径|诊断|根因|问题|现象|原因|答案|结果|记录|摘要|要点|主题|概述|"
    r"背景与问题|结论与做法|结论\s*/\s*做法|目标\s*/\s*结论|背景\s*/\s*结论|结论\s*[:：]\s*做法|"
    r"一句话结论|一句话总结|核心结论|结论速览|主要结论)\s*(?:[:：]\s*|\s+))"
)
_LEADING_DATE_RE = re.compile(
    r"^\s*(?:19|20)\d{2}\s*(?:[-_./年])\s*(?:1[0-2]|0?[1-9])\s*(?:[-_./月])\s*(?:3[01]|[12]\d|0?[1-9])(?!\d)\s*日?(?:\s+|\s*[-_—:：]\s*|$)"
)
_OPEN_TAIL = "（(【[「『《〈\"'“‘-—_:：,，、;；/\\|"
_CLOSE_TAIL = "）)】]」』》〉\"'”’"


def one_line(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def strip_markdown(text: str) -> str:
    value = re.sub(r"```.*?```", " ", text, flags=re.S)
    value = re.sub(r"`([^`]*)`", r"\1", value)
    value = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", value)
    value = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"^\s{0,3}#{1,6}\s+", "", value, flags=re.M)
    value = re.sub(r"^\s*(?:[-*+]|\d+[.)]|>)\s+", "", value, flags=re.M)
    value = re.sub(r"(\*\*|__|~~)", "", value)
    return one_line(value)


def _normalize(text: Any) -> str:
    # 不用 NFKC 处理正文：它会把中文全角逗号/冒号改成 ASCII，摘要读起来会变样；
    # 只折叠空白，标点清理交给 slug 的显式规则。
    return one_line(text)


def strip_leading_label(text: str) -> str:
    value = _normalize(text)
    value = re.sub(r"^#+\s*", "", value)
    for _ in range(2):
        new = _LEADING_LABEL_RE.sub("", value).strip()
        if new == value:
            break
        value = new
    return value


def strip_leading_date(text: str) -> str:
    value = _normalize(text)
    new = _LEADING_DATE_RE.sub("", value).strip()
    return new or value


def date_part(iso_text: Any, fallback: str = "") -> str:
    """从 ISO 时间/日期文本取 YYYY-MM-DD；无法解析时返回 fallback。"""
    match = re.search(r"((?:19|20)\d{2})[-/.](\d{1,2})[-/.](\d{1,2})", str(iso_text or ""))
    if match:
        return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    return fallback


def _trim_partial_word(value: str, next_char: str) -> str:
    """硬截断落在英文/数字单词中间时，退回该单词之前。"""
    if not value or not next_char:
        return value
    if not (value[-1].isascii() and value[-1].isalnum() and next_char.isascii() and next_char.isalnum()):
        return value
    cut = len(value)
    while cut > 0 and value[cut - 1].isascii() and (value[cut - 1].isalnum() or value[cut - 1] in "_+#.-"):
        cut -= 1
    trimmed = value[:cut].rstrip(" -_/·")
    return trimmed if len(trimmed) >= max(4, len(value) // 2) else value


def _tidy_tail(value: str) -> str:
    value = value.strip()
    while value and value[-1] in _OPEN_TAIL:
        value = value[:-1].rstrip()
    # 去掉成对但不再闭合的左括号/引号（例如截出“（DeepSe”只会在 partial word 处理）。
    for left, right in (("（", "）"), ("(", ")"), ("『", "』"), ("「", "」"), ("《", "》"), ("【", "】")):
        while value.count(left) > value.count(right) and left in value:
            idx = value.rfind(left)
            value = value[:idx].rstrip()
    return value.strip(" -_/·,，、;；:：")


def condense_summary(summary: Any, title: Any = "", limit: int = 44) -> str:
    """把一条摘要再压成一句“微摘要”（摘要的摘要），不添加原文没有的信息。"""
    raw = strip_leading_label(summary) or strip_leading_label(title) or _normalize(summary) or _normalize(title)
    raw = raw.replace("\n", " ")
    if not raw:
        return "（无摘要）"
    # 先按最强句末标点找首句（保留 ≤ limit 的完整首句）。
    best = ""
    for match in re.finditer(r"[。！？!?；;]", raw):
        if match.end() <= limit:
            best = raw[: match.start()]
            break
        break
    if best:
        result = best
    elif len(raw) <= limit:
        result = raw
    else:
        head = raw[:limit]
        # 退而求其次：优先在逗号/顿号/冒号处收口；没有标点才退到空格。
        # 至少保留 8 个字，避免只剩“背景”；空格收口比标点更晚时也不取，
        # 否则会出现 “...D 盘，C” 这种把下一个词的开头字母带进来的尾巴。
        punct = max((head.rfind(sep) for sep in "，,、：:；;"), default=-1)
        space = head.rfind(" ")
        if punct >= 7:
            result = head[:punct]
        elif space >= 7:
            result = head[:space]
        else:
            result = _trim_partial_word(head, raw[limit] if len(raw) > limit else " ")
    result = _tidy_tail(result)
    return result or _tidy_tail(raw[:limit]) or "（无摘要）"


def _slug(value: str, limit: int) -> str:
    # Windows 非法字符 + Obsidian wikilink/链接会误解析的字符。
    text = _normalize(value)
    text = text.replace("\u3000", " ")
    text = re.sub(r'[\\/:*?"<>|#^\[\]{}`%]+', "-", text)
    text = re.sub(r"[。！？!?；;，,、：:·•—–]+", "-", text)
    text = re.sub(r"[\x00-\x1f\x7f]+", "-", text)
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"-{2,}", "-", text)
    text = text.strip("- ._~()（）【】「」『』《》〈〉“”‘’'\"")
    while len(text) > limit:
        text = text[:limit]
    text = _tidy_tail(text).replace("。", "").strip("- ._~")
    # 文件名不能以点或空格结尾（Windows），也不能是保留设备名。
    text = text.strip(" .")
    if text.upper() in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"COM[1-9]|LPT[1-9]", text.upper()):
        text = f"记忆-{text}"
    return text or "记忆"


def stable_suffix(entry_id: Any, length: int = 6) -> str:
    """稳定短后缀：优先复用系统 id 的随机尾巴，否则由 id 的 SHA-256 派生。"""
    raw = str(entry_id or "").strip()
    tail = raw.rsplit("-", 1)[-1].lower()
    if raw.startswith("producer-") or raw.startswith("kb-"):
        tail = ""
    if re.fullmatch(r"[0-9a-f]{6,}", tail):
        return tail[-length:]
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return digest[:length]


def entry_label(summary: Any, title: Any = "", limit: int = FILENAME_LABEL_LIMIT) -> str:
    """长期/中期/短期记忆：优先用 summary 的自然断句，没有才退回 title。"""
    source = strip_leading_label(summary)
    if not source:
        source = strip_leading_date(title) if title else ""
    source = strip_leading_date(source)
    # 文件名可以比索引导航的微摘要略长，读起来才像一句话。
    return condense_summary(source, "", limit=limit)


def archive_label(title: Any, limit: int = ARCHIVE_LABEL_LIMIT) -> str:
    """归档笔记：title 是人工/系统提炼的短摘要，直接作为文件名主体。"""
    source = _normalize(title)
    source = _LEADING_LABEL_RE.sub("", source).strip()
    source = strip_leading_date(source)
    return source[:limit]


def make_filename(label: str, entry_id: Any, limit: int = FILENAME_LABEL_LIMIT) -> str:
    suffix = stable_suffix(entry_id)
    slug = _slug(label, limit)
    # 稳定后缀前留一个可读分隔符；若摘要结束在 ASCII 单词上也安全。
    room = max(8, MAX_FILENAME_CHARS - len(suffix) - 1)
    return f"{slug[:room].rstrip('- ._~')}-{suffix}.md"


def archive_filename(title: Any, entry_id: Any) -> str:
    return make_filename(archive_label(title), entry_id, limit=ARCHIVE_LABEL_LIMIT)


def entry_filename(entry_id: Any, title: Any = "", summary: Any = "", limit: int = FILENAME_LABEL_LIMIT) -> str:
    return make_filename(entry_label(summary, title, limit=limit), entry_id, limit=limit)


def memory_date(meta: dict[str, Any], fallback_iso: str = "") -> str:
    """固定日期字段：优先 date，其次 created_at/updated_at 的日期部分。"""
    for key in ("date", "created_at", "updated_at"):
        value = date_part(meta.get(key, ""))
        if value:
            return value
    return date_part(fallback_iso)
