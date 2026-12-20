#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Small, dependency-free bilingual retrieval engine for the memory system.

Why this exists
---------------
The old index filter required every whitespace-separated query token to be a
literal substring of title/summary/tags.  Chinese questions usually have no
spaces and contain filler words ("我的学号是多少"), so they missed even when
the answer was stored.  Bodies were only searched for archives and the old
scoring preferred long notes that repeated a common word.

This module implements a lightweight BM25F-like ranker:

* query analysis: English words, Chinese character bigrams, question-word and
  leading-pronoun stripping, small alias table for common course abbreviations;
* document analysis: title / tags / summary / body / taxonomy token bags, with
  English compound tokens split into parts (dsh-memory-system -> dsh, memory...);
* ranking: field boost, document-length normalisation, IDF, query coverage and
  exact-phrase bonuses; results carry matched fields, matched terms and a body
  snippet so the model can decide which entry to read in full.

No network, no third-party packages, no writes.  Callers cache indexed
documents keyed by file signature; this module only transforms in memory.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable

CJK = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
TOKEN_RE = re.compile(rf"[a-z0-9][a-z0-9+#._-]*|[{CJK}]+")

# field -> (boost, length-normalisation b).  Titles/tags are short and precise,
# body is long and only a supporting signal.
FIELD_CONFIG: dict[str, tuple[float, float]] = {
    "title": (4.2, 0.35),
    "tags": (3.2, 0.25),
    "summary": (2.1, 0.55),
    "body": (1.0, 0.75),
    "taxonomy": (0.25, 0.30),
}

_EN_STOP = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "am", "do", "does", "did", "what", "which", "who", "whom", "whose",
    "when", "where", "why", "how", "of", "to", "in", "on", "at", "for",
    "from", "by", "with", "and", "or", "it", "this", "that", "these",
    "those", "i", "my", "me", "we", "our", "you", "your", "please",
    "tell", "about", "can", "could", "would", "should", "there",
}

# Longer phrases first so that e.g. "为什么" is not partially eaten by "什么".
_ZH_QUESTION_PHRASES = sorted(
    [
        "保存在哪里", "保存在哪儿", "保存在哪个", "保存在哪", "保存在什么地方",
        "存放于哪里", "存放在哪里", "存放在哪儿", "存放在哪", "放在哪里", "放在哪儿", "放在哪",
        "装在哪里", "装在哪儿", "装在哪", "安装在哪里", "安装在哪儿", "安装在哪",
        "写在哪里", "写在哪", "位于哪里", "位于哪儿", "位于哪", "在哪儿", "在哪里", "在哪",
        "什么时候", "是什么", "是多少", "有多少", "为什么", "为何", "怎么样", "怎么办",
        "怎么", "如何", "叫什么", "什么", "哪些", "哪个", "哪里", "哪儿", "多少",
        "几个", "几点", "是否", "是不是", "有没有", "能不能", "可不可以", "可以吗", "支持吗",
        "我想知道", "帮我查一下", "帮我查", "帮我找", "帮忙查", "告诉我", "请问", "关于",
    ],
    key=len,
    reverse=True,
)
_ZH_LEADING = ("我们的", "我的", "你们的", "你的", "我想问", "想问", "想查", "查一下", "找一下")
_ZH_PARTICLES = {"了", "吗", "呢", "啊", "呀", "吧", "么", "的"}

# Single-character verbs/pronouns that carry no topical signal on their own.
# They are only dropped when they form a whole token ("做 eNSP 实验的…"),
# never from inside a content word.
_ZH_SINGLE_STOP = {
    "做", "干", "搞", "弄", "去", "来", "看", "找", "查", "问", "说", "想",
    "要", "能", "会", "可", "有", "在", "是", "我", "你", "他", "她", "它",
    "们", "请", "帮", "把", "用", "对", "给", "让", "和", "与", "及", "就",
    "都", "也", "还", "很", "再", "只", "被", "将", "这", "那", "哪",
}

# Meta words describe the *kind* of answer wanted rather than its topic.
# "做 eNSP 实验的注意事项" is about eNSP experiments; a note that merely has
# the tag 注意事项 is not thereby relevant.  Keep these terms in the query so
# exact matches still add a little rank, but at a much lower weight.
_ZH_META_TERMS = sorted(
    {
        "注意事项", "注意点", "注意", "要点", "方法", "步骤", "技巧", "经验",
        "建议", "提醒", "须知", "问题", "情况", "内容", "东西", "细节",
        "现在", "目前", "当前", "如今",
    },
    key=len,
    reverse=True,
)
_ZH_META_RE = re.compile("|".join(re.escape(term) for term in _ZH_META_TERMS))

ASCII_WEIGHT = 1.4
META_WEIGHT = 0.2
SYNONYM_WEIGHT = 0.85

# Small curated equivalence table.  Values are alternative ways the same fact
# is actually written in notes, not topic guesses.  An alternative term scores
# slightly lower, while coverage credits it as satisfying the original query
# term (so "学院改名" can match a note saying "名称已变更为…").
SYNONYMS: dict[str, list[str]] = {
    "改名": ["更名", "定名", "改称", "名称变更", "变更名称", "变更"],
    "更名": ["改名", "定名", "改称", "名称变更", "变更名称", "变更"],
    "定名": ["改名", "更名", "名称变更", "变更名称"],
    "改称": ["改名", "更名", "定名", "名称变更", "变更名称"],
    "名称变更": ["改名", "更名", "定名", "改称", "变更名称"],
    "变更名称": ["改名", "更名", "定名", "改称", "名称变更"],
    # "学院现在叫什么名字" is answered by notes saying "已定名为/名称已变更为".
    "名字": ["名称", "定名", "改名", "更名", "改称", "院名", "全称", "名称变更"],
    "名称": ["名字", "定名", "改名", "更名", "改称", "院名", "全称"],
}

# Questions asking *where/what the stored value is* should prefer a note that
# actually contains a concrete location (file path / URL), not merely one that
# mentions the same subject.  Example: the note "该天文期末答案文件末尾标注
# 了10道存疑题" shares the subject but does not answer "答案在哪".
_LOCATION_INTENT_RE = re.compile(
    r"在哪|哪里|哪儿|保存在|保存在哪|存放在|存放于|放在哪|收在哪|存到哪|路径|位置|地址|目录|装在哪|安装在哪|写在哪"
)
_PATH_VALUE_RE = re.compile(
    r"(?:[a-z]:[\\/]|https?://|\\\\[^\\\s]+\\|(?:^|[\s(（])[^\s，。；;()（）]+\.(?:md|docx?|pptx?|xlsx?|pdf|txt|png|jpe?g|csv|json|ya?ml|py|zip|html?)\b)",
    re.IGNORECASE,
)
LOCATION_BOOST = 1.28

# Unambiguous abbreviations the user actually uses.  Expansions get a lower
# weight than the original query so they add recall without dominating it.
ALIASES: dict[str, str] = {
    "高数": "高等数学",
    "线代": "线性代数",
    "大物": "大学物理",
    "计网": "计算机网络",
    "计组": "计算机组成原理",
    "计操": "计算机操作系统",
    "数电": "数字电子技术",
    "模电": "模拟电子技术",
    "离散": "离散数学",
    "软院": "软件学院",
    "史纲": "中国近现代史纲要",
    "思修": "思想道德与法治",
    "马原": "马克思主义基本原理",
    "毛概": "毛泽东思想和中国特色社会主义理论体系概论",
    "反重力": "antigravity",
}


def normalize(text: Any) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).casefold()


def _add_ascii(counts: Counter[str], token: str, weight: float = 1.0) -> None:
    cleaned = token.strip("._-")
    if not cleaned:
        return
    counts[cleaned] += weight
    parts = [part for part in re.split(r"[._-]+", cleaned) if part]
    if len(parts) > 1:
        for part in parts:
            if part != cleaned:
                counts[part] += weight * 0.65


def tokenize_text(text: Any) -> Counter[str]:
    """Token bag for a document field or query text."""
    counts: Counter[str] = Counter()
    for match in TOKEN_RE.finditer(normalize(text)):
        piece = match.group(0)
        if piece[0].isascii():
            _add_ascii(counts, piece)
            continue
        # Chinese unigrams allow one-character queries; bigrams are the main
        # retrieval unit because they approximate words without a dictionary.
        for char in piece:
            counts[char] += 1
        for index in range(len(piece) - 1):
            counts[piece[index : index + 2]] += 1
    return counts


def _clean_chinese_run(run: str) -> list[str]:
    text = run
    changed = True
    while changed:
        changed = False
        for prefix in _ZH_LEADING:
            if text.startswith(prefix):
                text = text[len(prefix) :]
                changed = True
                break
    for phrase in _ZH_QUESTION_PHRASES:
        if phrase in text:
            text = text.replace(phrase, " ")
    parts: list[str] = []
    for raw_part in text.split():
        part = raw_part
        if part in _ZH_PARTICLES:
            continue
        while len(part) > 1 and part[-1] in _ZH_PARTICLES - {"的"}:
            part = part[:-1]
        while len(part) > 2 and part.endswith("的"):
            part = part[:-1]
        if part and part not in _ZH_PARTICLES:
            parts.append(part)
    return parts


@dataclass
class QueryAnalysis:
    raw: str
    terms: list[tuple[str, float]] = field(default_factory=list)
    units: list[str] = field(default_factory=list)
    phrases: list[str] = field(default_factory=list)
    total_weight: float = 0.0
    # (concept weight, equivalent surface terms).  A concept counts as matched
    # when any surface term occurs, so synonym expansions add recall without
    # inflating the coverage denominator.
    concepts: list[tuple[float, list[str]]] = field(default_factory=list)
    wants_location: bool = False


def analyze_query(query: str) -> QueryAnalysis:
    analysis = QueryAnalysis(raw=query)
    norm = normalize(query)
    weights: dict[str, float] = {}
    concepts: list[tuple[float, list[str]]] = []
    units: list[str] = []
    phrases: list[str] = []

    def add_unit(unit: str) -> None:
        if unit and unit not in units:
            units.append(unit)

    def add_phrase(phrase: str) -> None:
        if len(phrase) >= 2 and phrase not in phrases:
            phrases.append(phrase)

    def add_weight(term: str, weight: float) -> None:
        weights[term] = max(weights.get(term, 0.0), weight)

    def expansion_terms(text: str) -> list[str]:
        """Chinese bigrams / ASCII tokens of a synonym variant (no concepts)."""
        terms: list[str] = []
        for match in TOKEN_RE.finditer(normalize(text)):
            piece = match.group(0)
            if piece[0].isascii():
                if piece not in _EN_STOP:
                    terms.append(piece)
            else:
                if len(piece) == 1:
                    if piece not in _ZH_SINGLE_STOP:
                        terms.append(piece)
                else:
                    for index in range(len(piece) - 1):
                        gram = piece[index : index + 2]
                        if gram not in terms:
                            terms.append(gram)
        return terms

    def add_zh_chunk(chunk: str, weight: float) -> None:
        if not chunk:
            return
        if len(chunk) == 1:
            if chunk in _ZH_SINGLE_STOP or chunk in _ZH_PARTICLES:
                return
            add_unit(chunk)
            add_weight(chunk, 0.35 * weight)
            concepts.append((0.35 * weight, [chunk]))
            return
        add_unit(chunk)
        add_phrase(chunk)
        for index in range(len(chunk) - 1):
            gram = chunk[index : index + 2]
            variants = [gram]
            for alternative in SYNONYMS.get(gram, ()):
                alt_phrase = normalize(alternative)
                add_phrase(alt_phrase)
                for alt_term in expansion_terms(alt_phrase):
                    if alt_term not in variants:
                        variants.append(alt_term)
                    add_weight(alt_term, weight * SYNONYM_WEIGHT)
            add_weight(gram, weight)
            concepts.append((weight, variants))

    def add_zh_run(run: str, multiplier: float = 1.0) -> None:
        if not run:
            # A modifier such as 的/和/与 separates two content parts.  Do not
            # manufacture junk bigrams across the boundary (验的 / 的注).
            return
        for piece in run.split("的"):
            if not piece:
                continue
            position = 0
            for match in _ZH_META_RE.finditer(piece):
                if match.start() > position:
                    add_zh_chunk(piece[position : match.start()], multiplier)
                add_zh_chunk(match.group(0), multiplier * META_WEIGHT)
                position = match.end()
            if position < len(piece):
                add_zh_chunk(piece[position:], multiplier)

    for match in TOKEN_RE.finditer(norm):
        piece = match.group(0)
        if piece[0].isascii():
            cleaned = piece.strip("._-")
            if not cleaned or cleaned in _EN_STOP:
                continue
            add_unit(cleaned)
            add_phrase(cleaned)
            add_weight(cleaned, ASCII_WEIGHT)
            concepts.append((ASCII_WEIGHT, [cleaned]))
            parts = [part for part in re.split(r"[._-]+", cleaned) if part]
            if len(parts) > 1:
                for part in parts:
                    if part != cleaned and part not in _EN_STOP:
                        add_weight(part, 0.6)
                        concepts.append((0.6, [part]))
            continue
        for run in _clean_chinese_run(piece):
            if run in _ZH_SINGLE_STOP or run in _ZH_PARTICLES:
                continue
            if len(run) > 1:
                add_phrase(run)
            add_zh_run(run)

    # Expand a handful of course/tool abbreviations.  Keep the full expansion
    # as a phrase so snippets and matched_terms show the real hit ("高等数学").
    for alias, expansion in ALIASES.items():
        if alias not in norm:
            continue
        expanded = normalize(expansion)
        add_phrase(expanded)
        for match in TOKEN_RE.finditer(expanded):
            piece = match.group(0)
            if piece[0].isascii():
                if piece not in _EN_STOP:
                    add_unit(piece)
                    add_weight(piece, 0.75)
                    concepts.append((0.75, [piece]))
            else:
                add_zh_run(piece, multiplier=0.75)

    analysis.terms = list(weights.items())
    analysis.concepts = concepts
    analysis.total_weight = sum(weight for weight, _variants in concepts)
    analysis.units = units
    analysis.phrases = phrases
    analysis.wants_location = bool(_LOCATION_INTENT_RE.search(norm))
    return analysis


@dataclass
class IndexedDocument:
    key: str
    tokens: dict[str, Counter[str]]
    lengths: dict[str, int]
    norm_fields: dict[str, str]
    raw_fields: dict[str, str]
    payload: dict[str, Any] = field(default_factory=dict)


def index_document(
    key: str,
    fields: dict[str, Any],
    payload: dict[str, Any] | None = None,
) -> IndexedDocument:
    tokens: dict[str, Counter[str]] = {}
    lengths: dict[str, int] = {}
    norm_fields: dict[str, str] = {}
    raw_fields: dict[str, str] = {}
    for name in FIELD_CONFIG:
        raw = str(fields.get(name, "") or "")
        normalized = normalize(raw)
        raw_fields[name] = raw
        norm_fields[name] = normalized
        counts = tokenize_text(normalized)
        tokens[name] = counts
        lengths[name] = sum(counts.values())
    return IndexedDocument(
        key=key,
        tokens=tokens,
        lengths=lengths,
        norm_fields=norm_fields,
        raw_fields=raw_fields,
        payload=dict(payload or {}),
    )


def _make_snippet(
    doc: IndexedDocument,
    analysis: QueryAnalysis,
    matched_terms: list[str],
    width: int = 120,
) -> str:
    body = re.sub(r"\s+", " ", doc.raw_fields.get("body", "")).strip()
    summary = re.sub(r"\s+", " ", doc.raw_fields.get("summary", "")).strip()
    title = re.sub(r"\s+", " ", doc.raw_fields.get("title", "")).strip()
    if not body and not summary and not title:
        return ""
    # Prefer body context.  When the match words only occur in the summary
    # (e.g. "记忆系统装在哪里" vs body "完整路径是 D:\..."), show the summary
    # together with the following body so the actual answer is not dropped.
    combined = " ".join(part for part in (summary, body) if part)
    contexts = [body, combined]
    if title:
        contexts.append(" ".join(part for part in (title, summary, body) if part))
    seen_contexts: set[str] = set()
    for source in contexts:
        if not source or source in seen_contexts:
            continue
        seen_contexts.add(source)
        source_cf = source.casefold()
        candidates: list[tuple[int, int, str]] = []
        for phrase in list(analysis.phrases) + list(matched_terms):
            candidate = str(phrase).casefold()
            if len(candidate) < 2:
                continue
            pos = source_cf.find(candidate)
            if pos >= 0:
                candidates.append((len(candidate), -pos, candidate))
        if not candidates:
            continue
        # Longest matching unit gives the most informative context; earliest wins ties.
        _, neg_pos, chosen = max(candidates, key=lambda item: (item[0], item[1]))
        pos = -neg_pos
        start = max(0, pos - 28)
        end = min(len(source), start + width)
        if end - start < width:
            start = max(0, end - width)
        snippet = source[start:end]
        if start > 0:
            snippet = "…" + snippet
        if end < len(source):
            snippet = snippet + "…"
        return snippet
    fallback = body or summary or title
    return fallback[:width] + ("…" if len(fallback) > width else "")


def rank_documents(
    documents: Iterable[IndexedDocument],
    query: str,
    *,
    min_coverage: float = 0.34,
    k1: float = 1.2,
) -> list[dict[str, Any]]:
    """Return ranked hits, best first.  Pure function; does not mutate inputs."""
    docs = list(documents)
    analysis = analyze_query(query)
    if not docs or not analysis.terms or analysis.total_weight <= 0:
        return []
    total_docs = len(docs)
    avg_len: dict[str, float] = {}
    for name in FIELD_CONFIG:
        total = sum(doc.lengths.get(name, 0) for doc in docs)
        avg_len[name] = max(1.0, total / total_docs)

    doc_freq: dict[str, int] = {}
    for term, _weight in analysis.terms:
        doc_freq[term] = sum(
            1
            for doc in docs
            if any(doc.tokens.get(name, {}).get(term, 0) for name in FIELD_CONFIG)
        )

    ranked: list[dict[str, Any]] = []
    for doc in docs:
        raw_score = 0.0
        matched_tokens: list[tuple[str, float]] = []
        matched_in: list[str] = []
        for term, weight in analysis.terms:
            present_fields = [
                name for name in FIELD_CONFIG if doc.tokens.get(name, {}).get(term, 0)
            ]
            if not present_fields:
                continue
            df = doc_freq.get(term, 0)
            idf = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
            pseudo_tf = 0.0
            for name, (boost, b) in FIELD_CONFIG.items():
                tf = doc.tokens.get(name, {}).get(term, 0)
                if not tf:
                    continue
                norm_len = 1.0 - b + b * doc.lengths.get(name, 0) / avg_len[name]
                pseudo_tf += boost * tf / max(0.05, norm_len)
            contribution = weight * idf * (pseudo_tf * (k1 + 1.0)) / (pseudo_tf + k1)
            raw_score += contribution
            matched_tokens.append((term, weight))
            for name in present_fields:
                if name not in matched_in:
                    matched_in.append(name)
        if raw_score <= 0:
            continue
        matched_weight = 0.0
        for concept_weight, variants in analysis.concepts:
            if any(
                doc.tokens.get(name, {}).get(term, 0)
                for term in variants
                for name in FIELD_CONFIG
            ):
                matched_weight += concept_weight
        coverage = matched_weight / analysis.total_weight
        if coverage < min_coverage:
            continue

        phrase_strength = 0.0
        for phrase in analysis.phrases:
            if phrase in doc.norm_fields.get("title", "") or phrase in doc.norm_fields.get("tags", ""):
                phrase_strength = max(phrase_strength, 1.0)
            elif phrase in doc.norm_fields.get("summary", ""):
                phrase_strength = max(phrase_strength, 0.6)
            elif phrase in doc.norm_fields.get("body", ""):
                phrase_strength = max(phrase_strength, 0.35)

        score = raw_score * (0.45 + 0.55 * coverage) * (1.0 + 0.30 * phrase_strength)
        if analysis.wants_location:
            searchable = " ".join(
                doc.norm_fields.get(name, "") for name in ("title", "summary", "body")
            )
            if _PATH_VALUE_RE.search(searchable):
                score *= LOCATION_BOOST

        # Human-readable matched terms: prefer the original query units/phrases
        # that literally occur (学号, 路由反射器, 高等数学).  If none literally
        # occur (partial bigram hit), fall back to the strongest matched grams.
        all_text = " ".join(doc.norm_fields.get(name, "") for name in FIELD_CONFIG)
        meaningful: list[str] = []
        for unit in analysis.units:
            if len(unit) >= 2 and unit in all_text and unit not in meaningful:
                meaningful.append(unit)
        if not meaningful:
            for term, _weight in sorted(matched_tokens, key=lambda item: (-item[1], -len(item[0]))):
                if len(term) >= 2 and term not in meaningful:
                    meaningful.append(term)
        if not meaningful:
            meaningful = [term for term, _weight in matched_tokens[:3]]

        ranked.append(
            {
                "key": doc.key,
                "payload": doc.payload,
                "score": round(score, 3),
                "coverage": round(coverage, 3),
                "matched_in": matched_in,
                "matched_terms": meaningful[:10],
                "snippet": _make_snippet(doc, analysis, meaningful),
            }
        )

    ranked.sort(
        key=lambda item: (
            -float(item["score"]),
            -float(item.get("payload", {}).get("updated_at_ts", 0) or 0),
            str(item["key"]),
        )
    )
    return ranked


def query_terms(query: str) -> list[str]:
    """Backward-compatible helper: analysed terms, longest/strongest first."""
    analysis = analyze_query(query)
    ordered = sorted(analysis.terms, key=lambda item: (-item[1], -len(item[0]), item[0]))
    return [term for term, _weight in ordered]
