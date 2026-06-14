"""Wiki CLI：本地检索 + 可选 LLM RAG 合成 + 可选微博智搜辅助。

默认由环境变量控制（测试见 ``tests/conftest.py`` 的 ``setdefault``）：

- ``SONA_WIKI_USE_LLM``：开启时用 ``workflow/wiki_rag`` 调用 tools profile 模型做 RAG。
- ``SONA_WIKI_WEIBO_AUX``：在事件概述/启示类问题下附加 ``weibo_aisearch`` 摘录进上下文。
- ``SONA_WIKI_NEO4J_PRIORITY``：熊猫/大熊猫相关问题时，**仅**走 ``tools/neo4j_qa``（Neo4j 检索 + 主答 LLM + 无证据时 LLM 兜底 + 质量评估），**不**走本地 Markdown 检索、``wiki_rag``、微博智搜与 wiki 候选回流。设为 ``0`` 则熊猫题也走普通 wiki。连接使用 ``NEO4J_*``，与 Graph RAG 的 ``SONA_NEO4J_*`` 分离。
- ``SONA_WIKI_GRAPH_SOURCE_DISPLAY_ROOT``：可选。来源 ``path`` 为绝对路径且文件在该目录下时，写入 ``path_display``（相对该根的短路径），CLI 优先展示。

Contract target (spec v1):
{
  "answer": str,
  "sources": [{"title": str, "path": str, "snippet": str, "score": float}]
}
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha1
from pathlib import Path
from typing import Any, Dict, List, Tuple

import yaml

from utils.path import get_opinion_analysis_kb_root
from utils.harness_memory import (
    append_example_memory,
    get_domain_policy,
    load_project_domain_routing,
)


@dataclass(slots=True)
class WikiSource:
    title: str
    path: str
    snippet: str
    score: float

    def to_dict(self) -> Dict[str, Any]:
        snip = _strip_yaml_frontmatter(self.snippet)
        if len(snip) > 220:
            snip = snip[:219].rstrip() + "…"
        return {
            "title": self.title,
            "path": self.path,
            "snippet": snip,
            "score": round(float(self.score), 4),
        }


@dataclass(slots=True)
class WikiCase:
    title: str
    domain: str
    actors: List[str]
    timeline: str
    risk_patterns: List[str]
    response_tactics: List[str]
    evidence: str
    report_path: str
    content: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "domain": self.domain,
            "actors": self.actors,
            "timeline": self.timeline,
            "risk_patterns": self.risk_patterns,
            "response_tactics": self.response_tactics,
            "evidence": self.evidence,
            "report_path": self.report_path,
            "content": self.content[:300],
        }


def _llm_excerpt_max_chars() -> int:
    raw = os.environ.get("SONA_WIKI_LLM_EXCERPT_CHARS", "12000").strip()
    try:
        n = int(raw)
    except Exception:
        n = 12000
    return max(800, min(n, 100_000))


def _output_candidate_enabled() -> bool:
    raw = str(os.environ.get("SONA_WIKI_OUTPUT_CANDIDATE_ENABLED", "true") or "").strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "no", "n", "off")


def _high_value_threshold() -> int:
    raw = str(os.environ.get("SONA_WIKI_HIGH_VALUE_THRESHOLD", "75") or "").strip()
    try:
        v = int(raw)
    except Exception:
        v = 75
    return max(40, min(v, 95))


def _min_sources_for_candidate() -> int:
    raw = str(os.environ.get("SONA_WIKI_CANDIDATE_MIN_SOURCES", "3") or "").strip()
    try:
        v = int(raw)
    except Exception:
        v = 3
    return max(1, min(v, 8))


def _safe_slug(text: str, max_len: int = 72) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", str(text or "").strip()).strip("_")
    if not s:
        s = "candidate"
    return s[:max_len]


def _is_time_sensitive_query(query: str) -> bool:
    q = str(query or "")
    time_keys = ("今天", "昨日", "刚刚", "最新", "实时", "现在", "本周", "本月", "热搜")
    return any(k in q for k in time_keys)


def _score_wiki_answer_value(query: str, answer: str, sources: List[WikiSource]) -> Dict[str, Any]:
    uniq_paths = {str(s.path or "") for s in sources if str(s.path or "").strip()}
    src_n = len(uniq_paths)
    report_like_n = sum(1 for s in sources if _wiki_path_is_report_like(s.path))
    avg_src_score = (
        sum(float(s.score or 0.0) for s in sources) / max(1, len(sources))
        if sources
        else 0.0
    )
    evidence = min(40.0, src_n * 8.0 + report_like_n * 3.0 + min(10.0, avg_src_score * 10.0))

    ans = str(answer or "")
    has_structure = 1.0 if ("###" in ans or "##" in ans or "1)" in ans or "1." in ans) else 0.0
    has_actionable = 1.0 if any(k in ans for k in ("建议", "可复核", "风险", "应对", "方法")) else 0.0
    q_quality = min(30.0, min(18.0, len(ans) / 75.0) + has_structure * 6.0 + has_actionable * 6.0)

    reusable_hits = sum(1 for k in ("方法论", "框架", "争议点", "风险点", "启示", "复盘", "机制") if k in ans)
    reuse = min(20.0, reusable_hits * 3.5 + (4.0 if len(ans) >= 400 else 0.0))

    stability = 10.0
    if _is_time_sensitive_query(query):
        stability = 4.0

    total = int(round(evidence + q_quality + reuse + stability))
    threshold = _high_value_threshold()
    high_value = bool(
        total >= threshold
        and src_n >= _min_sources_for_candidate()
        and evidence >= 18.0
    )
    return {
        "total": total,
        "threshold": threshold,
        "is_high_value": high_value,
        "dimensions": {
            "evidence": round(evidence, 2),
            "quality": round(q_quality, 2),
            "reuse": round(reuse, 2),
            "stability": round(stability, 2),
        },
        "features": {
            "source_count": src_n,
            "report_like_source_count": report_like_n,
            "avg_source_score": round(avg_src_score, 4),
            "answer_chars": len(ans),
            "time_sensitive_query": _is_time_sensitive_query(query),
        },
    }


def _write_output_candidate(
    *,
    wiki_root: Path,
    query: str,
    answer: str,
    sources: List[Dict[str, Any]],
    score_meta: Dict[str, Any],
) -> Dict[str, Any]:
    out_dir = wiki_root / "output" / "_candidates"
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = out_dir / "index.jsonl"
    q_hash = sha1(str(query or "").strip().encode("utf-8", errors="replace")).hexdigest()[:12]
    now = datetime.now()
    ts = now.strftime("%Y%m%d_%H%M%S")
    slug = _safe_slug(query, max_len=48)
    fname = f"{ts}_{slug}_{q_hash}.md"
    rel = Path("output") / "_candidates" / fname
    fp = wiki_root / rel

    rows: List[str] = []
    rows.append("---")
    rows.append(f"title: 候选沉淀：{query.strip()[:80]}")
    rows.append(f"created_at: {now.strftime('%Y-%m-%d %H:%M:%S')}")
    rows.append("wiki_section: output_candidate")
    rows.append(f"value_score: {int(score_meta.get('total', 0))}")
    rows.append(f"value_threshold: {int(score_meta.get('threshold', 0))}")
    rows.append(f"query_hash: {q_hash}")
    rows.append("auto_generated: true")
    rows.append("status: pending_review")
    rows.append("---")
    rows.append("")
    rows.append("## 原始问题")
    rows.append("")
    rows.append(query.strip())
    rows.append("")
    rows.append("## 回答内容")
    rows.append("")
    rows.append(answer.strip())
    rows.append("")
    rows.append("## 评分明细")
    rows.append("")
    dims = score_meta.get("dimensions") if isinstance(score_meta.get("dimensions"), dict) else {}
    for k in ("evidence", "quality", "reuse", "stability"):
        rows.append(f"- {k}: {dims.get(k, 0)}")
    rows.append("")
    rows.append("## 来源证据")
    rows.append("")
    for i, s in enumerate(sources[:8], 1):
        if not isinstance(s, dict):
            continue
        rows.append(f"{i}. {s.get('title', '')}")
        rows.append(f"   - path: {s.get('path', '')}")
        rows.append(f"   - score: {s.get('score', 0)}")
        sn = str(s.get("snippet", "")).strip().replace("\n", " ")
        if len(sn) > 160:
            sn = sn[:160].rstrip() + "…"
        rows.append(f"   - snippet: {sn}")
    rows.append("")
    rows.append("## 审核建议")
    rows.append("")
    rows.append("- [ ] 是否具备长期复用价值")
    rows.append("- [ ] 是否需改写为正式 output 页面")
    rows.append("- [ ] 是否需要补充更多证据来源")
    rows.append("")

    fp.write_text("\n".join(rows), encoding="utf-8")
    rec = {
        "created_at": int(time.time() * 1000),
        "query": query.strip(),
        "query_hash": q_hash,
        "candidate_path": str(rel.as_posix()),
        "value_score": int(score_meta.get("total", 0)),
        "value_threshold": int(score_meta.get("threshold", 0)),
        "source_count": int((score_meta.get("features") or {}).get("source_count", 0)),
    }
    with open(manifest, "a", encoding="utf-8", errors="replace") as wf:
        import json

        wf.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def _source_dicts_for_llm(sources: List[WikiSource], project_root: Path) -> List[Dict[str, Any]]:
    """
    为 RAG 合成拉取长摘录：检索阶段 ``snippet`` 仅 ~220 字，不足以支撑模型总结全文。
    """
    cap = _llm_excerpt_max_chars()
    out: List[Dict[str, Any]] = []
    for s in sources:
        d = s.to_dict()
        try:
            fp = (project_root / s.path).resolve()
            if fp.is_file():
                raw = fp.read_text(encoding="utf-8", errors="replace")
                body = _strip_yaml_frontmatter(raw[:480_000])
                long_snip = body[:cap].strip()
                if long_snip:
                    d["snippet"] = long_snip
        except Exception:
            pass
        out.append(d)
    return out


def _enrich_source_dicts_with_local_files(source_dicts: List[Dict[str, Any]], project_root: Path) -> None:
    """为每条来源补充本地绝对路径与 file:// URI，便于在终端或 IDE 中打开原文。

    ``path`` 可为项目相对路径，或磁盘绝对路径（常见于 Neo4j ``source_file``）。
    若设置 ``SONA_WIKI_GRAPH_SOURCE_DISPLAY_ROOT`` 且解析后的文件落在该目录下，则增加 ``path_display``（POSIX 相对路径）供展示。
    """
    pr = project_root.resolve()
    disp_root_raw = str(os.environ.get("SONA_WIKI_GRAPH_SOURCE_DISPLAY_ROOT", "") or "").strip()
    disp_base: Path | None = None
    if disp_root_raw:
        try:
            disp_base = Path(disp_root_raw).expanduser().resolve()
        except OSError:
            disp_base = None

    for d in source_dicts:
        rel = str(d.get("path") or "").strip()
        if not rel:
            continue
        try:
            raw_p = Path(rel).expanduser()
            if raw_p.is_absolute():
                p = raw_p.resolve()
            else:
                p = (pr / rel).resolve()
            if not p.is_file():
                continue
            d["abs_path"] = str(p)
            d["file_uri"] = p.as_uri()
            if disp_base is not None:
                try:
                    if p.is_relative_to(disp_base):
                        d["path_display"] = p.relative_to(disp_base).as_posix()
                except (ValueError, OSError):
                    pass
        except Exception:
            continue


def _tokenize(text: str) -> List[str]:
    t = str(text or "").lower()
    tokens = re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", t)
    stop = {
        "什么", "如何", "怎么", "请问", "一下", "一个", "我们", "你们", "这个", "那个",
        "以及", "并且", "可以", "进行", "问题", "区别", "通常", "发生",
    }
    out: List[str] = []
    for tok in tokens:
        if tok in stop:
            continue
        out.append(tok)
    return out


def _infer_domain_for_wiki_query(query: str) -> str:
    """
    领域编码（domain routing）的轻量推断：用于在召回阶段为特定领域的专题/概念页加权。

    约束：宁可保守（返回空字符串）也不要过度泛化，以免把“禁烟/吸烟”误路由到无关领域。
    """
    q = str(query or "").strip().lower()
    if not q:
        return ""
    # 控烟 / 禁烟 / 烟草治理
    smoking_keys = (
        "控烟",
        "禁烟",
        "吸烟",
        "抽烟",
        "二手烟",
        "烟草",
        "烟卡",
        "无烟",
        "电子烟",
        "公共场所吸烟",
        "吸烟区",
        "高铁站吸烟",
        "高铁站禁烟",
        "车站禁烟",
        "站内吸烟",
    )
    if any(k in q for k in smoking_keys):
        return "控烟"
    return ""


def _infer_domain_from_project_memory(query: str, *, project_root: Path) -> str:
    """
    使用可版本化的项目记忆（workflow/domain_routing.json）推断领域。

    设计原则：
    - 保守：无把握则返回空字符串
    - 可审计：规则来自配置文件
    """
    q = str(query or "").strip().lower()
    if not q:
        return ""
    cfg = load_project_domain_routing(project_root)
    domains = cfg.get("domains")
    if not isinstance(domains, dict):
        return ""
    for domain, spec in domains.items():
        if not isinstance(spec, dict):
            continue
        match = spec.get("match")
        if not isinstance(match, dict):
            continue
        keywords = match.get("keywords")
        if not isinstance(keywords, list):
            continue
        keys = [str(x).strip().lower() for x in keywords if str(x).strip()]
        if keys and any(k in q for k in keys):
            return str(domain)
    return ""


def _domain_seed_pages_from_policy(
    wiki_root: Path,
    *,
    project_root: Path,
    domain: str,
) -> List[Path]:
    """
    从项目记忆生成领域“种子页”（优先注入召回候选）。
    """
    dom = str(domain or "").strip()
    if not dom:
        return []
    policy = get_domain_policy(project_root, dom)
    if policy is None:
        return []

    seeds: List[Path] = []
    must = policy.must_include
    prefer = policy.prefer
    for rel in (must.get("concept_pages") or []) + (prefer.get("concept_pages") or []):
        p = (project_root / str(rel)).resolve()
        if p.is_file():
            seeds.append(p)
    for rel in (must.get("wiki_sources") or []):
        p = (project_root / str(rel)).resolve()
        if p.is_file():
            seeds.append(p)

    # 去重并保持顺序
    out: List[Path] = []
    seen: set[str] = set()
    for p in seeds:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _domain_injection_limits(project_root: Path, domain: str) -> Dict[str, Any]:
    policy = get_domain_policy(project_root, str(domain or "").strip())
    return policy.injection_limits if policy is not None else {}


def _domain_blocklisted_path(project_root: Path, domain: str, rel_path: str) -> bool:
    policy = get_domain_policy(project_root, str(domain or "").strip())
    if policy is None:
        return False
    bl = policy.blocklist
    if not isinstance(bl, dict):
        return False
    s = str(rel_path or "")
    contains = bl.get("path_contains")
    if isinstance(contains, list) and any(str(x) and str(x) in s for x in contains):
        return True
    return False


def _cap_domain_seed_chars_for_llm(
    *,
    project_root: Path,
    domain: str,
    llm_payloads: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    记忆约束：限制领域“种子资料”进入 LLM 的总字符预算，避免挤占事件本体证据。
    """
    lim = _domain_injection_limits(project_root, domain)
    max_chars = lim.get("max_seed_chars_for_llm")
    try:
        cap = int(max_chars)
    except Exception:
        cap = 0
    if cap <= 0:
        return llm_payloads

    policy = get_domain_policy(project_root, domain)
    if policy is None:
        return llm_payloads
    must = policy.must_include
    seed_paths = set()
    for rel in (must.get("concept_pages") or []) + (must.get("wiki_sources") or []):
        seed_paths.add(str(rel))

    used = 0
    out: List[Dict[str, Any]] = []
    for d in llm_payloads:
        if not isinstance(d, dict):
            continue
        nd = dict(d)
        rel = str(nd.get("path") or "").strip()
        sn = str(nd.get("snippet") or "")
        # 只对“必引种子”做预算限制；其它来源保持完整，有利于事件证据覆盖
        if rel and rel in seed_paths:
            remaining = max(0, cap - used)
            if remaining <= 0:
                nd["snippet"] = ""
            elif len(sn) > remaining:
                nd["snippet"] = sn[: max(0, remaining - 1)].rstrip() + "…"
                used = cap
            else:
                used += len(sn)
        out.append(nd)
    return out


def _domain_seed_pages(wiki_root: Path, domain: str) -> List[Path]:
    """
    为领域召回准备“种子页”：优先选择 concepts 下的总览页，其次补充若干高相关概念页。
    """
    dom = str(domain or "").strip()
    if not dom:
        return []
    cdir = wiki_root / "concepts"
    if not cdir.is_dir():
        return []

    def _p(name: str) -> Path:
        return cdir / f"{name}.md"

    seeds: List[Path] = []
    if dom == "控烟":
        for name in ("控烟", "烟草控制", "公共卫生", "公共健康", "政策法规"):
            fp = _p(name)
            if fp.is_file():
                seeds.append(fp)
        # 同时把领域专题的“源资料页”作为种子页注入（比概念页更容易提供可引用的长段落证据）。
        sdir = wiki_root / "sources"
        if sdir.is_dir():
            for fp in (
                sdir / "2025年控烟舆情分析年度报告0318.md",
                sdir / "2024第三季度控烟舆情监测报告_20250102.md",
                sdir / "2024年第四季度控烟舆情报告.md",
                sdir / "2024年控烟舆情监测年度报告0320.md",
                sdir / "2024年上半年控烟舆情报告1110.md",
                sdir / "2024年_烟卡_舆情专题分析报告.md",
            ):
                if fp.is_file():
                    seeds.append(fp)
    return seeds


def _cn_ngrams(text: str, *, min_len: int = 2, max_len: int = 4) -> List[str]:
    """Short Chinese n-grams (2–4 chars) inside each CJK run; helps index/path matching."""
    out: List[str] = []
    for m in re.finditer(r"[\u4e00-\u9fff]{2,}", str(text or "")):
        run = m.group(0)
        upper = min(max_len, len(run))
        for n in range(min_len, upper + 1):
            for i in range(0, len(run) - n + 1):
                out.append(run[i : i + n])
    return out


def _ngrams_for_relevance_bonus(ngrams: List[str] | None, *, min_len: int = 3) -> List[str]:
    """仅用语义更长的 n-gram 参与加分，避免「效应」「问题」等二字泛匹配污染检索。"""
    if not ngrams:
        return []
    return [g for g in ngrams if len(g) >= min_len]


def _meme_or_slang_intent(raw_query: str) -> bool:
    """梗/网络用语/段子类问法，走事件型叙述而非「可验证的概念课」。"""
    q = str(raw_query or "")
    keys = (
        "什么梗",
        "啥梗",
        "梗是什么",
        "梗指",
        "网络用语",
        "谐音梗",
        "段子",
        "出自哪",
        "出自哪里",
        "怎么来的",
        "什么来头",
    )
    return any(k in q for k in keys)


def _definitional_intent(raw_query: str) -> bool:
    q = str(raw_query or "")
    if _meme_or_slang_intent(q):
        return False
    keys = ("什么是", "是啥", "何谓", "定义", "概念", "含义", "指什么", "怎么理解")
    return any(k in q for k in keys)


def _event_overview_intent(raw_query: str) -> bool:
    """用户要「事件梗概/始末」而非抽象概念课。"""
    q = str(raw_query or "")
    keys = (
        "什么事件",
        "啥事件",
        "怎么回事",
        "来龙去脉",
        "事件概述",
        "事件经过",
        "事件始末",
        "前因后果",
        "背景是什么",
        "发生了什么",
    )
    return any(k in q for k in keys)


def _event_insights_intent(raw_query: str) -> bool:
    """事件延伸：启示、教训、评价类问题（可辅以微博讨论线索）。"""
    q = str(raw_query or "")
    keys = (
        "启示",
        "教训",
        "反思",
        "借鉴",
        "意味着什么",
        "对我们有什么",
        "后续影响",
        "怎么看",
        "评价一下",
        "有何影响",
    )
    return any(k in q for k in keys)


def _domain_seed_index_score(raw_query: str) -> float:
    """领域种子页的软注入强度。

    精确事实/判断题应靠正文命中进入结果；只有宽泛的舆情分析、策略、复盘类问题才给领域
    playbook/总览页保底加权。
    """
    q = str(raw_query or "")
    broad_keys = (
        "舆情",
        "分析",
        "研判",
        "复盘",
        "策略",
        "应对",
        "风险",
        "机制",
        "框架",
        "案例",
        "启示",
        "教训",
        "怎么看",
        "评价",
    )
    if _event_overview_intent(q) or _event_insights_intent(q) or any(k in q for k in broad_keys):
        return 0.55
    return 0.0


def _should_enrich_with_weibo(raw_query: str) -> bool:
    v = os.environ.get("SONA_WIKI_WEIBO_AUX", "true").strip().lower()
    if v in ("0", "false", "no", "n", "off"):
        return False
    return (
        _meme_or_slang_intent(raw_query)
        or _event_overview_intent(raw_query)
        or _event_insights_intent(raw_query)
    )


def _wiki_llm_enabled() -> bool:
    # 显式设置空字符串时 os.environ.get 会返回 ""，默认 "true" 不会生效，此处按「未配置=开启」处理
    raw = os.environ.get("SONA_WIKI_USE_LLM")
    if raw is None:
        return True
    s = str(raw).strip()
    if s == "":
        return True
    return s.lower() in ("1", "true", "yes", "y", "on")


def _wiki_neo4j_priority_enabled() -> bool:
    """为 True 时，熊猫/大熊猫相关问题只走 ``neo4j_qa``，不走路径 wiki。"""
    raw = str(os.environ.get("SONA_WIKI_NEO4J_PRIORITY", "1") or "").strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "no", "n", "off")


def _wiki_sources_from_neo4j_rows(rows: List[Dict[str, str]], *, query: str) -> List[WikiSource]:
    """将 Neo4j 命中行转为 WikiSource（供 ``neo4j_qa`` 结果映射为 wiki 的 sources 列表）。"""
    out: List[WikiSource] = []
    _ = query
    for row in rows[:20]:
        subj = str(row.get("subject") or "").strip()
        pred = str(row.get("predicate") or "").strip()
        obj = str(row.get("object") or "").strip()
        ev = str(row.get("evidence") or "").strip()
        src = str(row.get("source_file") or "").strip()
        title = f"图谱：{subj or '节点'} —{pred or '关系'}→ {obj or '节点'}"
        if len(title) > 118:
            title = title[:117].rstrip() + "…"
        snippet_lines = [f"{subj} —[{pred}]→ {obj}"]
        if ev:
            snippet_lines.append(f"证据摘录：{ev[:520]}")
        snippet = "\n".join(snippet_lines)
        if len(snippet) > 1200:
            snippet = snippet[:1199].rstrip() + "…"
        path = src if src else "neo4j://knowledge-graph"
        try:
            ts = float(row.get("total_score") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        score = round(0.88 + min(0.11, ts / 200.0), 4)
        out.append(WikiSource(title=title, path=path, snippet=snippet, score=score))
    return out


def _wiki_neo4j_persona_from_style(style: str) -> str:
    """将 ``/wiki`` 的 style 映射到 ``neo4j_qa`` 的 persona。"""
    s = str(style or "").strip().lower()
    if s in ("teach", "teacher", "tutorial"):
        return "educator"
    if s in ("kid", "child"):
        return "kid"
    if s in ("expert", "pro"):
        return "expert"
    if s in ("story", "narrative"):
        return "story"
    return "default"


def _answer_wiki_via_neo4j_qa_only(
    *,
    query: str,
    normalized_query: str,
    style: str,
    project_root: Path,
    topk_hint: int,
) -> Dict[str, Any]:
    """
    熊猫相关问题：只执行 ``tools.neo4j_qa.neo4j_qa`` 工具链（与 CLI ``neo4j_qa`` 一致），
    不执行 Markdown 检索、wiki_rag、微博、高价值候选写入等。
    """
    from tools.neo4j_qa import neo4j_qa

    root = project_root.resolve()
    persona = _wiki_neo4j_persona_from_style(style)
    try:
        tk = max(12, min(int(topk_hint or 20), 40))
    except Exception:
        tk = 20
    raw_env = str(os.environ.get("SONA_WIKI_NEO4J_TOP_K", "") or "").strip()
    if raw_env:
        try:
            tk = max(8, min(int(raw_env), 50))
        except ValueError:
            pass
    strict_raw = str(os.environ.get("SONA_WIKI_NEO4J_STRICT", "true") or "").strip().lower()
    strict_mode = strict_raw not in ("0", "false", "no", "n", "off")

    raw = neo4j_qa.invoke(
        {
            "question": query,
            "top_k": tk,
            "database": "",
            "strict_mode": strict_mode,
            "persona": persona,
        }
    )
    if not isinstance(raw, str):
        raw = str(raw)
    try:
        obj: Dict[str, Any] = json.loads(raw)
    except json.JSONDecodeError:
        return {
            "answer": "熊猫图谱问答返回了非 JSON 结果，请检查 neo4j_qa 工具输出。",
            "sources": [],
            "_wiki_meta": {
                "normalized_query": normalized_query,
                "wiki_route": "neo4j_qa_only",
                "fallback_used": True,
                "llm_used": True,
                "neo4j_qa_raw_preview": raw[:800],
                "weibo_aux": {"used": False},
                "output_candidate": {"created": False, "reason": "neo4j_qa_only_parse_error"},
            },
        }

    answer = str(obj.get("answer") or "").strip()
    evidences = obj.get("evidences") if isinstance(obj.get("evidences"), list) else []
    rows: List[Dict[str, str]] = []
    for e in evidences:
        if not isinstance(e, dict):
            continue
        rows.append(
            {
                "subject": str(e.get("subject") or ""),
                "predicate": str(e.get("predicate") or ""),
                "object": str(e.get("object") or ""),
                "evidence": str(e.get("evidence") or ""),
                "source_file": str(e.get("source_file") or ""),
                "topic": str(e.get("topic") or ""),
                "total_score": str(e.get("total_score") or ""),
            }
        )
    wiki_srcs = _wiki_sources_from_neo4j_rows(rows, query=query)
    source_dicts = [s.to_dict() for s in wiki_srcs]
    _enrich_source_dicts_with_local_files(source_dicts, root)

    err = str(obj.get("error") or "").strip()
    meta: Dict[str, Any] = {
        "normalized_query": normalized_query,
        "wiki_route": "neo4j_qa_only",
        "fallback_used": not bool(obj.get("ok")),
        "retrieved_count": len(rows),
        "rerank_enabled": False,
        "retrieval_debug": {},
        "domain": "熊猫图谱",
        "weibo_aux": {"used": False},
        "llm_used": True,
        "neo4j_prefetch": {
            "used": bool(rows),
            "rows": len(rows),
            "error": err,
        },
        "neo4j_qa": {
            "ok": obj.get("ok"),
            "answer_mode": obj.get("answer_mode"),
            "rows_count": obj.get("rows_count"),
            "database": obj.get("database"),
            "persona": persona,
            "top_k": tk,
            "strict_mode": strict_mode,
            "quality": obj.get("quality") if isinstance(obj.get("quality"), dict) else {},
            "hit_graph": obj.get("hit_graph") if isinstance(obj.get("hit_graph"), dict) else {},
            "query_plan": obj.get("query_plan"),
        },
        "output_candidate": {"created": False, "reason": "neo4j_qa_only_route"},
    }
    if err:
        meta["neo4j_qa_error"] = err

    return {
        "answer": answer or "（本轮未生成正文，请查看 _wiki_meta.neo4j_qa）",
        "sources": source_dicts,
        "_wiki_meta": meta,
    }


_FRONTMATTER_RE = re.compile(r"^---\s*[\s\S]*?^---\s*\n?", re.MULTILINE)
_YAML_META_LINE = re.compile(
    r"^(title|source_file|updated_at|wiki_section|source_type|confidence|tags)\s*:",
    re.IGNORECASE,
)


def _strip_yaml_frontmatter(text: str) -> str:
    """
    去掉 YAML front matter。检索块常被截断在 220 字以内，可能没有闭合的第二个 ``---``，
    此时仍应剥掉 ``--- title: ...`` 这类噪声行。
    """
    t = str(text or "").lstrip("\ufeff")
    if not t.startswith("---"):
        return t
    m = _FRONTMATTER_RE.match(t)
    if m:
        return t[m.end() :].lstrip()
    lines = t.splitlines()
    if not lines or not lines[0].strip().startswith("---"):
        return t
    # 有开头 --- 但未在片段内闭合：剥 metadata / tags 短行，直到 Markdown 正文
    i = 1
    while i < len(lines):
        ls = lines[i].strip()
        if not ls:
            i += 1
            continue
        if ls == "---" or (ls.startswith("---") and len(ls) <= 4):
            return "\n".join(lines[i + 1 :]).lstrip() or t
        if _YAML_META_LINE.match(ls):
            i += 1
            continue
        if ls.startswith("##") or re.match(r"^#\s+\S", ls):
            return "\n".join(lines[i:]).lstrip()
        if ls.startswith("- ") and len(ls) < 120 and "http" not in ls and "://" not in ls:
            i += 1
            continue
        return "\n".join(lines[i:]).lstrip()
    return t


# 从检索片段拼答案时去掉「文章自我指涉」句，避免答非所问（用户要事件事实而非书评腔）
_META_SMEAR_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"本文从[^。]{0,120}分析事件[^。]*。"),
    re.compile(r"倡导[「\"][^」\"]{2,48}[」\"][^。]{0,60}。"),
    re.compile(r"本文作者从[^。]{0,120}。"),
)


def _prune_article_meta_sentences(text: str) -> str:
    t = str(text or "")
    for pat in _META_SMEAR_PATTERNS:
        t = pat.sub("", t)
    return re.sub(r"\s+", " ", t).strip()


def _normalize_query(query: str) -> str:
    q = str(query or "").strip()
    drop_words = [
        "请问",
        "请用",
        "请你",
        "请",
        "解释",
        "说明",
        "一下",
        "通常",
        "如何",
        "什么是",
        "有什么区别",
    ]
    for w in drop_words:
        q = q.replace(w, " ")
    q = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", q)
    q = re.sub(r"\s+", " ", q).strip()
    return q


def _chunk_text(text: str, max_chars: int = 220) -> List[str]:
    lines = [x.strip() for x in str(text or "").splitlines() if x.strip()]
    chunks: List[str] = []
    cur = ""
    for ln in lines:
        if len(cur) + len(ln) + 1 > max_chars and cur:
            chunks.append(cur)
            cur = ln
        else:
            cur = f"{cur} {ln}".strip()
    if cur:
        chunks.append(cur)
    return chunks


def _score(query_tokens: List[str], chunk: str, *, ngrams: List[str] | None = None) -> float:
    c_tokens = set(_tokenize(chunk))
    if not query_tokens and not ngrams:
        return 0.0
    base = 0.0
    if query_tokens and c_tokens:
        hit = sum(1 for t in set(query_tokens) if t in c_tokens)
        base = hit / max(1, len(set(query_tokens)))
    bonus = 0.0
    ng_use = _ngrams_for_relevance_bonus(ngrams, min_len=3)
    if ng_use:
        ch = str(chunk or "")
        bh = sum(1 for g in set(ng_use) if g in ch)
        bonus = min(0.35, 0.08 * bh)
    return min(1.0, base + bonus)


def _rerank_score(raw_score: float, *, normalized_query: str, source: WikiSource) -> float:
    bonus = 0.0
    nq = normalized_query.replace(" ", "")
    snippet = source.snippet.replace(" ", "")
    title = source.title.replace(" ", "")
    if nq and nq in snippet:
        bonus += 0.35
    if nq and nq in title:
        bonus += 0.2
    # reward sources that mention any query token in title/path
    q_tokens = _tokenize(normalized_query)
    if q_tokens:
        title_path = f"{source.title} {source.path}"
        hit = sum(1 for t in set(q_tokens) if t in title_path)
        bonus += min(0.2, hit * 0.05)
    return raw_score + bonus


def _stem_fingerprint(stem: str) -> str:
    """
    宽松文档指纹：合并同一报告在 ``sources/output_*.md`` 与 ``output/*.md``
    等多路径下的重复收录，避免 RAG 上下文堆叠同文多段。
    """
    s = re.sub(r"(?i)^output_", "", str(stem or "").strip())
    s = re.sub(r"[0-9_（）\s().-]+", "", s)
    return s


def _is_entity_stub_source(src: WikiSource) -> bool:
    """
    过滤自动生成的实体占位页（常见「## 定义」下仅「证据不足」），
    避免污染 LLM 上下文并诱发「全文证据不足」式回答。
    """
    p = str(src.path or "").replace("\\", "/")
    if "/entities/" not in p:
        return False
    sn = _strip_yaml_frontmatter(str(src.snippet or ""))
    if re.search(r"定义\s*证据不足", sn):
        return True
    if "证据不足" in sn and len(sn.strip()) < 200:
        return True
    return False


def _wiki_path_is_report_like(path: str) -> bool:
    """是否为 ``sources/``、``wiki/output/`` 或 ``cases/`` 下的正文型词条。"""
    p = str(path or "").replace("\\", "/")
    return (
        "/references/wiki/sources/" in p
        or "/references/wiki/output/" in p
        or "/references/wiki/cases/" in p
    )


def _filter_entities_when_report_docs_present(ranked: List[WikiSource]) -> List[WikiSource]:
    """
    当检索已命中报告/综述类正文时，压低仅含链接或占位语的实体页，
    避免与长篇报告重复占位、拉低 RAG 叙事质量。
    """
    has_doc = any(_wiki_path_is_report_like(x.path) and float(x.score) >= 0.28 for x in ranked)
    if not has_doc:
        return ranked
    return [
        x
        for x in ranked
        if not (
            "/entities/" in str(x.path or "").replace("\\", "/")
            and float(x.score) < 0.45
        )
    ]


def _resolve_wiki_root(project_root: Path) -> Path | None:
    env = str(os.environ.get("SONA_WIKI_ROOT", "") or "").strip()
    if env:
        p = Path(env).expanduser()
        if not p.is_absolute():
            p = project_root / p
        if p.is_dir():
            return p
    default = get_opinion_analysis_kb_root(project_root) / "references" / "wiki"
    if default.is_dir():
        return default
    return None


def _score_index_line(query_tokens: List[str], line: str, *, ngrams: List[str] | None = None) -> float:
    low = line.lower()
    score = 0.0
    if query_tokens:
        hit = sum(1 for t in set(query_tokens) if t in low)
        score = hit / max(1, len(set(query_tokens)))
    bonus = 0.0
    ng_use = _ngrams_for_relevance_bonus(ngrams, min_len=3)
    if ng_use:
        uniq = set(ng_use)
        bh = sum(1 for g in uniq if g in line)
        bonus = min(0.45, 0.12 * bh)
    return min(1.0, score + bonus)


_INDEX_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")

_WIKI_HUB_RELS = (
    "sources/output_舆情分析方法论.md",
    "sources/output_舆情分析深度研究资料.md",
    "sources/output_舆情分析可参考的一些深度观点.md",
)


def _hub_fallback_candidates(wiki_root: Path, *, max_pages: int) -> List[Tuple[Path, float, str]]:
    out: List[Tuple[Path, float, str]] = []
    for rel in _WIKI_HUB_RELS:
        if len(out) >= max_pages:
            break
        p = (wiki_root / rel).resolve()
        try:
            p.relative_to(wiki_root.resolve())
        except Exception:
            continue
        if p.is_file():
            out.append((p, 0.08, f"hub:{rel}"))
    return out


def _parse_index_candidates(
    wiki_root: Path,
    *,
    raw_query: str,
    query_tokens: List[str],
    normalized_query: str,
    max_pages: int,
) -> List[Tuple[Path, float, str]]:
    index_path = wiki_root / "index.md"
    if not index_path.is_file():
        return []
    ngrams = _cn_ngrams(normalized_query or raw_query)
    want_concept = _definitional_intent(raw_query)
    ranked: List[Tuple[Path, float, str]] = []
    try:
        with open(index_path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line.startswith("- "):
                    continue
                ls = _score_index_line(query_tokens, line, ngrams=ngrams)
                m = _INDEX_LINK_RE.search(line)
                if not m:
                    continue
                rel = str(m.group(2) or "").strip()
                if not rel.endswith(".md"):
                    continue
                # 禁止「只要是定义问法就给所有 concepts/ 加权重」——会与查询零相关仍进候选（如 蝴蝶效应 → AI_影响）
                if want_concept and rel.startswith("concepts/") and ls > 0:
                    ls = min(1.0, ls + 0.22)
                target = (wiki_root / rel).resolve()
                try:
                    target.relative_to(wiki_root.resolve())
                except Exception:
                    continue
                if not target.is_file():
                    continue
                if ls <= 0:
                    continue
                ranked.append((target, float(ls), line))
    except Exception:
        return []

    ranked.sort(key=lambda x: x[1], reverse=True)
    dedup: List[Tuple[Path, float, str]] = []
    seen: set[str] = set()
    for p, s, ln in ranked:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        dedup.append((p, s, ln))
        if len(dedup) >= max_pages:
            break
    if not dedup:
        dedup = _hub_fallback_candidates(wiki_root, max_pages=min(max_pages, 6))
    return dedup


def _wiki_cases_dir_line_for_scoring(file_path: Path) -> str:
    """读取 ``cases/*.md`` 的标题与正文开头，用于无需手工维护 index 也能召回案例。"""
    try:
        raw = file_path.read_text(encoding="utf-8", errors="replace")[:12_000]
    except Exception:
        return file_path.stem
    title = file_path.stem
    meta, body = _split_yaml_frontmatter(raw)
    if isinstance(meta, dict):
        title = str(meta.get("title") or title).strip() or title
    body = body[:400].replace("\n", " ")
    return f"{title} {body}".strip()


def _wiki_cases_dir_candidates(
    wiki_root: Path,
    *,
    raw_query: str,
    query_tokens: List[str],
    normalized_query: str,
    max_pages: int = 24,
) -> List[Tuple[Path, float, str]]:
    """将自动生成的案例页注入 Wiki 检索候选，避免依赖手工 index。"""
    cdir = wiki_root / "cases"
    if not cdir.is_dir():
        return []
    files = [p for p in cdir.glob("*.md") if p.is_file() and p.name.upper() != "README.MD"]
    if not files:
        return []
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    ngrams = _cn_ngrams(normalized_query or raw_query)
    ranked: List[Tuple[Path, float, str]] = []
    for fp in files[: max(1, min(int(max_pages), 80))]:
        line_for_score = _wiki_cases_dir_line_for_scoring(fp)
        ls = _score_index_line(query_tokens, line_for_score, ngrams=ngrams)
        if ls <= 0:
            continue
        rel = f"cases/{fp.name}"
        preview = line_for_score.replace("\n", " ")[:200]
        ranked.append((fp.resolve(), float(ls), f"- [{rel}]({rel}) - {preview}"))
    ranked.sort(key=lambda x: x[1], reverse=True)
    return ranked[:max_pages]


def _split_yaml_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    raw = str(text or "")
    if not raw.lstrip().startswith("---"):
        return {}, raw
    start = raw.find("---")
    end = raw.find("\n---", start + 3)
    if end < 0:
        return {}, raw
    try:
        meta = yaml.safe_load(raw[start + 3 : end]) or {}
    except Exception:
        meta = {}
    body = raw[end + 4 :].lstrip("\n")
    return (meta if isinstance(meta, dict) else {}), body


def _coerce_str_list(val: Any) -> List[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        return [val.strip()]
    return []


def _coerce_timeline_text(val: Any) -> str:
    if isinstance(val, list):
        return " ".join(str(x).strip() for x in val if str(x).strip())
    return str(val or "").strip()


def _coerce_case_evidence(val: Any) -> str:
    if isinstance(val, list):
        return "\n".join(str(x).strip() for x in val if str(x).strip())
    return str(val or "").strip()


def _case_evidence_blob(case: WikiCase) -> str:
    return (
        f"{case.title}\n{case.domain}\n{' '.join(case.actors)}\n{case.timeline}\n"
        f"{' '.join(case.risk_patterns)}\n{' '.join(case.response_tactics)}\n"
        f"{case.evidence}\n{case.content}"
    ).lower()


def _infer_case_domain_hint(query: str) -> str:
    q = str(query or "")
    hints = (
        ("交通", ("高铁", "铁路", "地铁", "公交", "乘客", "列车", "交通")),
        ("健康", ("健康", "医疗", "医院", "医生", "烟草", "控烟", "电子烟")),
        ("大熊猫", ("熊猫", "大熊猫", "动物园", "饲养")),
        ("消费", ("品牌", "消费", "广告", "营销", "OPPO", "产品")),
        ("教育", ("学校", "高校", "大学", "学生", "教师", "教育")),
        ("文化传媒", ("综艺", "明星", "饭圈", "影视", "节目")),
    )
    for domain, keys in hints:
        if any(k in q for k in keys):
            return domain
    return ""


def _infer_case_risk_hint(query: str) -> str:
    q = str(query or "")
    for key in ("服务争议", "投诉", "次生舆情", "饭圈", "低俗营销", "算法", "回应过慢", "反转", "切割"):
        if key in q:
            return key
    return ""


def _infer_platform_hint(q: str) -> str:
    s = str(q or "")
    if "小红书" in s:
        return "小红书"
    if "微博" in s or "weibo" in s.lower():
        return "微博"
    if "微信" in s:
        return "微信"
    if "抖音" in s:
        return "抖音"
    if "哔哩" in s or "bilibili" in s.lower() or "B站" in s or "b站" in s:
        return "B站"
    if "知乎" in s:
        return "知乎"
    if "快手" in s:
        return "快手"
    return ""


def _infer_time_token(q: str) -> str:
    s = str(q or "")
    m = re.search(r"(20\d{2})\s*年", s)
    if m:
        return m.group(1)
    m2 = re.search(r"\b(20\d{2})\b", s)
    if m2:
        return m2.group(1)
    return ""


def _load_case_library(project_root: Path) -> List[Tuple[Path, WikiCase]]:
    cases_dir = get_opinion_analysis_kb_root(project_root) / "references" / "wiki" / "cases"
    if not cases_dir.is_dir():
        return []

    results: List[Tuple[Path, WikiCase]] = []
    for fp in sorted(cases_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        if fp.name.upper() == "README.MD":
            continue
        try:
            raw = fp.read_text(encoding="utf-8", errors="replace")
            meta, body = _split_yaml_frontmatter(raw)
            case = WikiCase(
                title=str(meta.get("title") or fp.stem),
                domain=str(meta.get("domain") or ""),
                actors=_coerce_str_list(meta.get("actors")),
                timeline=_coerce_timeline_text(meta.get("timeline")),
                risk_patterns=_coerce_str_list(meta.get("risk_patterns")),
                response_tactics=_coerce_str_list(meta.get("response_tactics")),
                evidence=_coerce_case_evidence(meta.get("evidence")),
                report_path=str(meta.get("report_path") or ""),
                content=body,
            )
            results.append((fp, case))
        except Exception:
            continue
    return results


def search_cases(
    query: str = "",
    *,
    domain: str = "",
    actors: str = "",
    risk_patterns: str = "",
    platform: str = "",
    time_contains: str = "",
    project_root: Path | None = None,
) -> List[Dict[str, Any]]:
    """从 ``cases/*.md`` 检索案例；支持领域、主体、风险、平台、时间筛选。"""
    root = (project_root or Path(__file__).resolve().parents[1]).resolve()
    q_raw = str(query or "")
    q = q_raw.lower()
    domain_f = (domain or _infer_case_domain_hint(q_raw)).strip()
    risk_f = (risk_patterns or _infer_case_risk_hint(q_raw)).strip()
    actor_f = str(actors or "").strip()
    platform_f = (platform or _infer_platform_hint(q_raw)).strip()
    time_f = (time_contains or _infer_time_token(q_raw)).strip()
    query_tokens = [t for t in _tokenize(q) if len(t) >= 2]

    results: List[Dict[str, Any]] = []
    for fp, case in _load_case_library(root):
        blob = _case_evidence_blob(case)
        timeline = str(case.timeline or "").lower()

        if platform_f:
            pf = platform_f.lower()
            platform_hit = pf in blob or pf in timeline
            if platform_f in ("B站", "b站"):
                platform_hit = platform_hit or any(x in blob for x in ("bilibili", "哔哩", "b站"))
            if not platform_hit:
                continue
        if time_f and time_f not in blob and time_f not in timeline:
            continue

        score = 0.0
        reasons: List[str] = []
        if domain_f and domain_f in str(case.domain):
            score += 3.0
            reasons.append(f"领域匹配「{domain_f}」")
        if actor_f and any(actor_f in str(a) for a in case.actors):
            score += 2.0
            reasons.append(f"主体命中「{actor_f}」")
        if risk_f and any(risk_f in str(r) for r in case.risk_patterns):
            score += 3.0
            reasons.append(f"风险类型命中「{risk_f}」")
        tok_hits = sum(1 for tok in set(query_tokens) if tok in blob)
        if tok_hits:
            score += min(5.0, tok_hits * 0.8)
            reasons.append(f"query 词命中×{tok_hits}")
        if platform_f:
            score += 1.2
            reasons.append(f"平台痕迹「{platform_f}」")
        if time_f:
            score += 1.0
            reasons.append(f"时间相关「{time_f}」")

        if score <= 0:
            continue
        try:
            rel_path = fp.resolve().relative_to(root).as_posix()
        except ValueError:
            rel_path = str(fp)
        ev_raw = str(case.evidence or "")
        results.append(
            {
                "title": case.title,
                "domain": case.domain,
                "actors": case.actors,
                "risk_patterns": case.risk_patterns,
                "timeline": case.timeline,
                "response_tactics_preview": case.response_tactics[:3],
                "evidence_excerpt": ev_raw.replace("\n", " ").strip()[:220],
                "similarity_reason": "；".join(reasons) if reasons else "与查询相关",
                "score": round(score, 3),
                "report_path": case.report_path,
                "wiki_path": rel_path,
            }
        )

    results.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
    return results[:10]


def _format_risk_cell(risks: Any) -> str:
    if isinstance(risks, list):
        return "、".join(str(x) for x in risks if str(x).strip())
    return str(risks or "")


def _compare_cases_summary(matches: List[Dict[str, Any]], *, top_n: int = 3) -> str:
    if len(matches) < 2:
        return ""
    head = matches[: min(top_n, len(matches))]
    merged_risks: List[str] = []
    for m in head:
        for r in m.get("risk_patterns") or []:
            s = str(r).strip()
            if s and s not in merged_risks:
                merged_risks.append(s)
    parts: List[str] = ["### 相似案例横向对照（摘要）", ""]
    if merged_risks:
        parts.append(f"- 涉及风险维度：{'；'.join(merged_risks[:8])}")
    tactic_lines: List[str] = []
    for idx, m in enumerate(head, 1):
        prev = m.get("response_tactics_preview") or []
        if isinstance(prev, list) and prev:
            tactic_lines.append(f"- 案例{idx}「{str(m.get('title', ''))[:40]}」侧重：{'；'.join(str(x) for x in prev[:2])}")
    if tactic_lines:
        parts.append("- 处置/回应侧重点：")
        parts.extend(tactic_lines)
    parts.append("")
    return "\n".join(parts)


def answer_case_query(
    query: str,
    *,
    project_root: Path | None = None,
) -> Dict[str, Any]:
    matches = search_cases(query=query, project_root=project_root)
    if not matches:
        return {"answer": "未找到匹配案例", "cases": [], "comparison": ""}

    lines: List[str] = []
    for idx, item in enumerate(matches[:5], 1):
        lines.append(
            f"{idx}. {item['title']}\n"
            f"领域：{item['domain']}\n"
            f"风险：{_format_risk_cell(item.get('risk_patterns'))}\n"
            f"相似度说明：{item['similarity_reason']}\n"
            f"案例文件：{item.get('wiki_path', '')}"
        )
    comparison = _compare_cases_summary(matches)
    body = "\n\n".join(lines)
    if comparison:
        body = body + "\n\n" + comparison
    return {"answer": body, "cases": matches, "comparison": comparison}


def _sources_from_markdown_file(
    file_path: Path,
    *,
    project_root: Path,
    query_tokens: List[str],
    normalized_query: str,
    index_line_score: float,
    ngrams: List[str] | None = None,
) -> List[WikiSource]:
    out: List[WikiSource] = []
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return out
    # Large pages: avoid scanning entire file for MVP latency
    head = _strip_yaml_frontmatter(text[:240_000])
    for chunk in _chunk_text(head):
        s = _score(query_tokens, chunk, ngrams=ngrams)
        if s <= 0 and index_line_score <= 0:
            continue
        base = max(s, 0.0) + min(0.35, float(index_line_score) * 0.25)
        if base <= 0:
            continue
        source = WikiSource(
            title=file_path.stem,
            path=str(file_path.relative_to(project_root)),
            snippet=chunk[:220],
            score=base,
        )
        source.score = _rerank_score(source.score, normalized_query=normalized_query, source=source)
        out.append(source)
    return out


def _legacy_candidate_files(project_root: Path) -> List[Path]:
    candidates: List[Path] = []
    for rel in (
        "docs/specs",
        "prompt",
        "tests/fixtures/README.md",
    ):
        p = project_root / rel
        if p.is_file():
            candidates.append(p)
            continue
        if p.is_dir():
            candidates.extend(sorted(p.glob("*.md")))
    return [p for p in candidates if p.exists() and p.is_file()]


def retrieve_wiki_sources(query: str, *, topk: int = 6, project_root: Path | None = None) -> List[WikiSource]:
    root = (project_root or Path(__file__).resolve().parents[1]).resolve()
    normalized_query = _normalize_query(query)
    query_tokens = _tokenize(normalized_query or query)
    ngrams = _cn_ngrams(normalized_query or str(query or ""))
    ranked: List[WikiSource] = []

    wiki_root = _resolve_wiki_root(root)
    index_used = False
    index_hits = 0
    pages_scanned = 0
    domain: str | None = None

    if wiki_root is not None:
        domain = _infer_domain_from_project_memory(query, project_root=root) or _infer_domain_for_wiki_query(query)
        domain_seeds = _domain_seed_pages_from_policy(wiki_root, project_root=root, domain=domain) or _domain_seed_pages(
            wiki_root, domain
        )
        lim = _domain_injection_limits(root, domain)
        try:
            max_seed_pages = int(lim.get("max_seed_pages", 0))
        except Exception:
            max_seed_pages = 0
        if max_seed_pages <= 0:
            max_seed_pages = 8
        seed_index_score = _domain_seed_index_score(query)
        # 领域编码：先扫描领域种子页。精确事实问答不因“领域相关”硬加分，避免泛化资料挤入来源列表。
        for seed in domain_seeds[: max(1, min(max_seed_pages, 20))]:
            ranked.extend(
                _sources_from_markdown_file(
                    seed,
                    project_root=root,
                    query_tokens=query_tokens,
                    normalized_query=normalized_query,
                    index_line_score=seed_index_score,
                    ngrams=ngrams,
                )
            )
            pages_scanned += 1

        candidates = _parse_index_candidates(
            wiki_root,
            raw_query=str(query or ""),
            query_tokens=query_tokens,
            normalized_query=normalized_query,
            max_pages=28,
        )
        case_cands = _wiki_cases_dir_candidates(
            wiki_root,
            raw_query=str(query or ""),
            query_tokens=query_tokens,
            normalized_query=normalized_query,
            max_pages=24,
        )
        seen_cand_paths: set[str] = set()
        merged_candidates: List[Tuple[Path, float, str]] = []
        for p, s, ln in case_cands + candidates:
            key = str(p)
            if key in seen_cand_paths:
                continue
            seen_cand_paths.add(key)
            merged_candidates.append((p, s, ln))
            if len(merged_candidates) >= 44:
                break
        candidates = merged_candidates
        index_used = True
        index_hits = len(candidates)
        for page_path, line_score, _line in candidates:
            relp = ""
            try:
                relp = str(page_path.relative_to(root).as_posix())
            except Exception:
                relp = str(page_path)
            if domain and _domain_blocklisted_path(root, domain, relp):
                continue
            ranked.extend(
                _sources_from_markdown_file(
                    page_path,
                    project_root=root,
                    query_tokens=query_tokens,
                    normalized_query=normalized_query,
                    index_line_score=line_score,
                    ngrams=ngrams,
                )
            )
            pages_scanned += 1

        log_path = wiki_root / "log.md"
        qlow = str(query or "").lower()
        log_keys = (
            "log",
            "ingest",
            "更新",
            "索引",
            "维护",
            "lint",
            "收录",
            "同步",
            "changelog",
            "变更",
            "新增",
            "入库",
            "时间线",
            "最近更新",
            "wiki日志",
            "审计",
        )
        if log_path.is_file() and any(k in qlow for k in log_keys):
            ranked.extend(
                _sources_from_markdown_file(
                    log_path,
                    project_root=root,
                    query_tokens=query_tokens,
                    normalized_query=normalized_query,
                    index_line_score=0.15,
                    ngrams=ngrams,
                )
            )
            pages_scanned += 1

    # Fallback: small dev corpus + specs (keeps tests/dev usable if wiki path missing)
    if not ranked:
        for file_path in _legacy_candidate_files(root):
            ranked.extend(
                _sources_from_markdown_file(
                    file_path,
                    project_root=root,
                    query_tokens=query_tokens,
                    normalized_query=normalized_query,
                    index_line_score=0.0,
                    ngrams=ngrams,
                )
            )

    # Anchor boosting: for event-like queries, ensure key entity/phrase matches get a small lift.
    q0 = re.sub(r"\s+", "", str(query or ""))
    anchor_terms: List[str] = []
    if "12306" in q0:
        anchor_terms.extend(["12306", "铁路12306"])
    m_gap = re.search(r"相隔\d{1,2}(?:个)?车厢", q0)
    if m_gap:
        anchor_terms.append(m_gap.group(0).replace("个车厢", "车厢"))
    for seg in re.findall(r"[\u4e00-\u9fff]{3,6}", q0):
        if seg in {"舆情分析", "事件分析", "分析报告"}:
            continue
        anchor_terms.append(seg)
        if len(anchor_terms) >= 10:
            break
    seen_a: set[str] = set()
    dedup_a: List[str] = []
    for t in anchor_terms:
        s = str(t or "").strip()
        if not s:
            continue
        if s in seen_a:
            continue
        seen_a.add(s)
        dedup_a.append(s)
    anchor_terms = dedup_a[:10]

    if anchor_terms:
        for s in ranked:
            hay = f"{s.title} {s.snippet}"
            if any(t in hay for t in anchor_terms[:6]):
                s.score = float(s.score) + 0.08

    ranked.sort(key=lambda x: x.score, reverse=True)
    if ranked:
        best_score = float(ranked[0].score or 0.0)
        if best_score >= 0.30:
            floor = max(0.14, best_score * 0.50)
            focused = [x for x in ranked if float(x.score or 0.0) >= floor]
            if focused:
                ranked = focused
    # 若存在非占位来源，则丢弃「实体页 + 定义证据不足」类片段
    non_stub = [x for x in ranked if not _is_entity_stub_source(x)]
    if non_stub:
        ranked = non_stub
    ranked = _filter_entities_when_report_docs_present(ranked)

    # 多样性：每文件最多 1 段；并按 stem 指纹去重（同源多路径只保留高分一条）
    out: List[WikiSource] = []
    seen_path_count: Dict[str, int] = {}
    seen_fp: set[str] = set()
    for item in ranked:
        cnt = seen_path_count.get(item.path, 0)
        if cnt >= 1:
            continue
        fp = _stem_fingerprint(Path(item.path).stem)
        if fp and fp in seen_fp:
            continue
        if fp:
            seen_fp.add(fp)
        out.append(item)
        seen_path_count[item.path] = cnt + 1
        if len(out) >= max(1, min(int(topk), 12)):
            break

    min_evidence = float(os.environ.get("SONA_WIKI_MIN_EVIDENCE_SCORE", "0.09") or "0.09")
    if out and max(s.score for s in out) < min_evidence:
        # 若存在 anchor_term 命中，则保留命中来源以避免“有相关但整体分数偏低”被清空
        if anchor_terms:
            kept: List[WikiSource] = []
            for s in out:
                hay = f"{s.title} {s.snippet}"
                if any(t in hay for t in anchor_terms[:6]):
                    kept.append(s)
            out = kept[: max(1, min(int(topk), 6))] if kept else []
        else:
            out = []

    # Attach lightweight debug meta via a side-channel object is not possible here; caller adds meta.
    # We stash on function attribute for tests/debug only (best-effort).
    retrieve_wiki_sources._last_debug = {  # type: ignore[attr-defined]
        "wiki_root": str(wiki_root) if wiki_root else "",
        "index_used": index_used,
        "index_hits": index_hits,
        "pages_scanned": pages_scanned,
        "domain": domain,
    }
    return out


def _focus_terms_for_answer(query: str) -> List[str]:
    q = re.sub(r"\s+", "", str(query or ""))
    stop = {
        "大熊猫",
        "熊猫",
        "是否",
        "是不是",
        "什么",
        "怎么",
        "如何",
        "为何",
        "为啥",
        "这个",
        "那个",
        "一下",
        "属于",
    }
    terms: List[str] = []
    terms.extend([t for t in _tokenize(q) if t not in stop])
    terms.extend([g for g in _cn_ngrams(q, min_len=2, max_len=4) if g not in stop])
    out: List[str] = []
    seen: set[str] = set()
    for t in sorted(terms, key=len, reverse=True):
        s = str(t or "").strip()
        if not s or s in seen:
            continue
        if len(s) <= 1:
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= 18:
            break
    return out


def _best_markdown_section_for_answer(
    source: WikiSource,
    *,
    project_root: Path | None,
    query: str,
    max_chars: int = 1200,
) -> str:
    if project_root is None:
        return source.snippet
    try:
        fp = (project_root / source.path).resolve()
        if not fp.is_file():
            return source.snippet
        text = _strip_yaml_frontmatter(fp.read_text(encoding="utf-8", errors="replace")[:480_000])
    except Exception:
        return source.snippet

    lines = [ln.rstrip() for ln in text.splitlines()]
    focus_terms = _focus_terms_for_answer(query)
    if not focus_terms:
        focus_terms = _focus_terms_for_answer(source.snippet)
    best_idx = 0
    best_score = -1
    for i, line in enumerate(lines):
        compact = re.sub(r"\s+", "", line)
        if not compact:
            continue
        score = sum(1 for t in focus_terms if t and t in compact)
        if line.lstrip().startswith("#"):
            score += 1
        if score > best_score:
            best_score = score
            best_idx = i

    start = best_idx
    for j in range(best_idx, max(-1, best_idx - 10), -1):
        if lines[j].lstrip().startswith("#"):
            start = j
            break

    level = 7
    m = re.match(r"^(#{1,6})\s+", lines[start].lstrip())
    if m:
        level = len(m.group(1))

    selected: List[str] = []
    total = 0
    for line in lines[start:]:
        if selected:
            hm = re.match(r"^(#{1,6})\s+", line.lstrip())
            if hm and len(hm.group(1)) <= level:
                break
        selected.append(line)
        total += len(line) + 1
        if total >= max_chars:
            break
    excerpt = "\n".join(selected).strip()
    return excerpt or source.snippet


def _clean_answer_line(line: str) -> str:
    s = str(line or "").strip()
    s = re.sub(r"^#{1,6}\s*", "", s)
    s = re.sub(r"^\s*[-*]\s*", "", s)
    s = re.sub(r"^\*\*([^*]+)\*\*\s*[:：]?\s*", r"\1：", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _extract_evidence_points(excerpt: str, query: str, *, limit: int = 4) -> List[str]:
    lines: List[str] = []
    in_sources = False
    for raw in str(excerpt or "").splitlines():
        line = _clean_answer_line(raw)
        if not line or line == "---":
            continue
        if line == "信息来源：":
            in_sources = True
            continue
        if in_sources:
            continue
        if line == "辟谣：":
            continue
        lines.append(line)
    focus_terms = _focus_terms_for_answer(query)
    scored: List[Tuple[int, int, str]] = []
    for idx, line in enumerate(lines):
        if line.startswith("变体："):
            continue
        score = sum(1 for t in focus_terms if t and t in line)
        if any(k in line for k in ("全身麻醉", "专业兽医", "无痛感", "无意识", "伦理审查", "动物福利", "偷换概念", "人工授精", "遗传多样性")):
            score += 3
        if line.startswith("辟谣"):
            score += 2
        if score > 0:
            scored.append((score, -idx, line))
    scored.sort(reverse=True)
    out: List[str] = []
    seen: set[str] = set()
    for _score_v, _neg_idx, line in scored:
        if line in seen:
            continue
        seen.add(line)
        out.append(line)
        if len(out) >= limit:
            break
    if not out:
        out = lines[:limit]
    return out


def _compose_extractive_answer(
    query: str,
    sources: List[WikiSource],
    *,
    project_root: Path | None,
    style_l: str,
    key_phrase: str,
) -> str:
    primary = sources[0]
    excerpt = _best_markdown_section_for_answer(primary, project_root=project_root, query=query)
    evidence = _strip_yaml_frontmatter(excerpt)
    evidence_flat = _prune_article_meta_sentences(evidence)
    points = _extract_evidence_points(evidence, query)
    q = str(query or "")

    if "虐待" in q and any(k in evidence_flat for k in ("电刺激", "电击取精", "全身麻醉", "偷换概念")):
        lead = (
            "结论：按当前知识库证据，规范的“电刺激采精”不应直接等同于虐待。"
            "判断关键在于是否由专业兽医在麻醉、低强度刺激和动物福利审查下执行；"
            "把专业术语里的“电刺激”说成日常意义上的“电击虐待”，属于偷换概念，证据上是不成立的。"
        )
    elif "谣言" in evidence_flat and "辟谣" in evidence_flat:
        lead = f"结论：当前知识库把「{q.strip() or key_phrase}」归为需要辟谣/澄清的说法，应以原始证据和权威说明为准。"
    else:
        lead = f"结论：基于当前检索证据，关于「{q.strip() or key_phrase}」的判断如下。"

    if style_l == "teach":
        rows = [lead, "", "证据要点："]
        rows.extend(f"- {p}" for p in points[:4])
        rows.append("")
        rows.append(f"主要依据：{primary.title}。")
        return "\n".join(rows).strip()

    concise_points = "；".join(points[:2])
    tail = f"依据：{primary.title}。"
    return f"{lead} {concise_points}。{tail}".strip()


def _compose_template_answer(
    query: str,
    sources: List[WikiSource],
    style_l: str,
    key_phrase: str,
    *,
    project_root: Path | None = None,
) -> str:
    """无 LLM 或 LLM 失败时的拼接答案（与历史行为一致）。"""

    def _evidence_body(max_chars: int = 520) -> str:
        parts: List[str] = []
        for s in sources[:3]:
            frag = _prune_article_meta_sentences(_strip_yaml_frontmatter(s.snippet))
            if frag.strip():
                parts.append(frag.strip())
        merged = " ".join(parts)
        if len(merged) > max_chars:
            return merged[: max_chars - 1].rstrip() + "…"
        return merged

    if _meme_or_slang_intent(query):
        body = _evidence_body(520)
        fallback = _prune_article_meta_sentences(_strip_yaml_frontmatter(sources[0].snippet))[:360]
        if style_l == "teach":
            return (
                f"关于「{query.strip()}」（梗/说法，以检索摘录为准）：\n"
                f"1) 大致指什么；2) 出处与语境；3) 讨论里常被提到的争议点。\n"
                f"要点：{body if body else fallback}"
            )
        lead = f"{query.strip()}：" if query.strip() else ""
        return f"{lead}{body if body else fallback}"

    if _event_overview_intent(query):
        body = _evidence_body(520)
        if style_l == "teach":
            return (
                f"针对「{query.strip()}」，按检索材料整理事件梗概（细节以引用原文为准）：\n"
                f"1) 触发点；2) 升级过程；3) 当前争议焦点。\n"
                f"要点：{body if body else sources[0].snippet[:200]}"
            )
        lead = f"{query.strip()}：" if query.strip() else ""
        return f"{lead}{body if body else sources[0].snippet[:360]}"

    if style_l == "teach" and _definitional_intent(query):
        raw_snip = _prune_article_meta_sentences(_strip_yaml_frontmatter(sources[0].snippet))
        return (
            f"{query}（核心关键词：{key_phrase}）：可先把它理解为一个可验证的概念问题。\n"
            f"1) 先看定义与边界；2) 再看典型案例；3) 最后看实务判断要点。\n"
            f"基于当前检索证据，核心结论是：{raw_snip[:96]}..."
        )
    return _compose_extractive_answer(
        query,
        sources,
        project_root=project_root,
        style_l=style_l,
        key_phrase=key_phrase,
    )


def answer_wiki_query(
    query: str,
    *,
    topk: int = 6,
    style: str = "concise",
    project_root: Path | None = None,
) -> Dict[str, Any]:
    try:
        from utils.env_loader import get_env_config

        get_env_config()
    except Exception:
        pass

    root = (project_root or Path(__file__).resolve().parents[1]).resolve()
    normalized_query = _normalize_query(query)
    try:
        topk_in = int(topk or 6)
    except Exception:
        topk_in = 6
    q0 = re.sub(r"\s+", "", str(query or ""))
    dynamic_topk = topk_in
    if any(k in q0 for k in ("回应", "通报", "说明", "事件", "一事", "舆情")) or "12306" in q0:
        dynamic_topk = max(dynamic_topk, 9)

    if _wiki_neo4j_priority_enabled():
        try:
            from tools.neo4j_qa import is_panda_graph_wiki_query

            if is_panda_graph_wiki_query(query):
                try:
                    return _answer_wiki_via_neo4j_qa_only(
                        query=query,
                        normalized_query=normalized_query,
                        style=style,
                        project_root=root,
                        topk_hint=dynamic_topk,
                    )
                except Exception as exc:
                    return {
                        "answer": (
                            "熊猫图谱问答（neo4j_qa）执行失败。"
                            f"请检查 NEO4J_* 与模型配置及网络。详情：{exc}"
                        ),
                        "sources": [],
                        "_wiki_meta": {
                            "normalized_query": normalized_query,
                            "wiki_route": "neo4j_qa_only",
                            "fallback_used": True,
                            "llm_used": False,
                            "neo4j_qa_invoke_error": str(exc),
                            "weibo_aux": {"used": False},
                            "output_candidate": {"created": False, "reason": "neo4j_qa_invoke_failed"},
                        },
                    }
        except Exception:
            pass

    try:
        from tools.oprag import _maybe_incremental_wiki_compile, _wiki_auto_compile_on_query_enabled

        if _wiki_auto_compile_on_query_enabled():
            _maybe_incremental_wiki_compile(limit=200)
    except Exception:
        pass
    # Dynamic topk: event overview / entity-heavy queries benefit from a wider recall set.
    wiki_sources = retrieve_wiki_sources(query, topk=dynamic_topk, project_root=project_root)
    sources = wiki_sources
    if not sources:
        return {
            "answer": "当前证据不足，未在知识库中检索到足够相关片段。建议缩小问题范围或换更具体关键词继续追问。",
            "sources": [],
            "_wiki_meta": {
                "normalized_query": normalized_query,
                "fallback_used": True,
                "fallback_reason": "insufficient_evidence",
                "retrieved_count": 0,
                "retrieval_debug": getattr(retrieve_wiki_sources, "_last_debug", {}),
                "neo4j_prefetch": {"used": False, "rows": 0},
            },
        }

    key_phrase = (normalized_query or query).strip()
    style_l = str(style).strip().lower()
    source_dicts = [s.to_dict() for s in sources]
    _enrich_source_dicts_with_local_files(source_dicts, root)

    weibo_aux_text = ""
    weibo_meta: Dict[str, Any] = {"used": False}
    if _should_enrich_with_weibo(query):
        from workflow.wiki_rag import fetch_weibo_snippets_for_wiki

        topic = (key_phrase or query.strip())[:120]
        weibo_aux_text, weibo_meta = fetch_weibo_snippets_for_wiki(topic=topic, limit=8)

    domain_for_meta = _infer_domain_from_project_memory(query, project_root=root) or _infer_domain_for_wiki_query(query)
    meta: Dict[str, Any] = {
        "normalized_query": normalized_query,
        "fallback_used": False,
        "retrieved_count": len(sources),
        "rerank_enabled": True,
        "retrieval_debug": getattr(retrieve_wiki_sources, "_last_debug", {}),
        "domain": domain_for_meta,
        "weibo_aux": weibo_meta,
        "neo4j_prefetch": {"used": False, "rows": 0},
    }

    llm_used = False
    llm_error = ""
    answer = ""
    llm_payloads = _source_dicts_for_llm(sources, root)
    domain_for_llm = _infer_domain_from_project_memory(query, project_root=root) or _infer_domain_for_wiki_query(query)
    if domain_for_llm:
        llm_payloads = _cap_domain_seed_chars_for_llm(
            project_root=root,
            domain=domain_for_llm,
            llm_payloads=llm_payloads,
        )
    _enrich_source_dicts_with_local_files(llm_payloads, root)
    # #region agent log
    try:
        import json
        import time

        with open(
            "/Users/biaowenhuang/Documents/sona-master/.cursor/debug-cec23a.log",
            "a",
            encoding="utf-8",
        ) as _wf:
            _wf.write(
                json.dumps(
                    {
                        "sessionId": "cec23a",
                        "hypothesisId": "H_env",
                        "location": "wiki_cli.answer_wiki_query",
                        "message": "pre_llm",
                        "data": {
                            "sources_n": len(sources),
                            "wiki_use_llm_raw": os.environ.get("SONA_WIKI_USE_LLM", ""),
                            "llm_enabled": _wiki_llm_enabled(),
                            "first_llm_snip_len": len(str((llm_payloads[0] or {}).get("snippet") or ""))
                            if llm_payloads
                            else 0,
                        },
                        "timestamp": int(time.time() * 1000),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    except Exception:
        pass
    # #endregion
    if _wiki_llm_enabled():
        try:
            from workflow.wiki_rag import synthesize_wiki_rag_answer

            wb_for_llm = weibo_aux_text if isinstance(weibo_meta, dict) and weibo_meta.get("used") else None
            answer = synthesize_wiki_rag_answer(
                query=query,
                style=style_l,
                sources=llm_payloads,
                weibo_aux=wb_for_llm,
            )
            llm_used = True
        except Exception as exc:
            llm_error = str(exc)
            answer = _compose_template_answer(query, sources, style_l, key_phrase, project_root=root)
    else:
        answer = _compose_template_answer(query, sources, style_l, key_phrase, project_root=root)

    meta["llm_used"] = llm_used
    if llm_error:
        meta["llm_error"] = llm_error

    # 半自动回流：高价值回答自动入 output/_candidates，正式 output 仍由人工审核。
    try:
        score_meta = _score_wiki_answer_value(query=query, answer=answer, sources=sources)
        meta["value_score"] = score_meta
        wiki_root = _resolve_wiki_root(root)
        if (
            _output_candidate_enabled()
            and wiki_root is not None
            and bool(score_meta.get("is_high_value"))
        ):
            rec = _write_output_candidate(
                wiki_root=wiki_root,
                query=query,
                answer=answer,
                sources=source_dicts,
                score_meta=score_meta,
            )
            meta["output_candidate"] = {
                "created": True,
                "path": rec.get("candidate_path", ""),
                "score": rec.get("value_score", 0),
                "threshold": rec.get("value_threshold", 0),
            }
            # 样例记忆：把高价值候选沉淀为可检索样例，供回归评测/检索策略迭代。
            try:
                append_example_memory(
                    root,
                    record={
                        "type": "wiki_output_candidate",
                        "domain": domain_for_meta,
                        "query": str(query or "").strip(),
                        "query_hash": str(rec.get("query_hash") or ""),
                        "candidate_path": str(rec.get("candidate_path") or ""),
                        "value_score": int(rec.get("value_score") or 0),
                        "value_threshold": int(rec.get("value_threshold") or 0),
                        "sources": [
                            {"title": s.get("title", ""), "path": s.get("path", ""), "score": s.get("score", 0)}
                            for s in (source_dicts[:8] if isinstance(source_dicts, list) else [])
                            if isinstance(s, dict)
                        ],
                    },
                )
            except Exception:
                pass
        else:
            meta["output_candidate"] = {
                "created": False,
                "reason": "below_threshold_or_disabled",
                "score": int(score_meta.get("total", 0)),
                "threshold": int(score_meta.get("threshold", 0)),
            }
    except Exception as exc:
        meta["output_candidate"] = {
            "created": False,
            "error": str(exc),
        }

    # #region agent log
    try:
        import json
        import time

        with open(
            "/Users/biaowenhuang/Documents/sona-master/.cursor/debug-cec23a.log",
            "a",
            encoding="utf-8",
        ) as _wf:
            _wf.write(
                json.dumps(
                    {
                        "sessionId": "cec23a",
                        "hypothesisId": "H_post",
                        "location": "wiki_cli.answer_wiki_query",
                        "message": "post_llm",
                        "data": {
                            "llm_used": llm_used,
                            "answer_len": len(str(answer or "")),
                            "llm_error_prefix": (llm_error or "")[:800],
                        },
                        "timestamp": int(time.time() * 1000),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    except Exception:
        pass
    # #endregion

    return {
        "answer": answer,
        "sources": source_dicts,
        "_wiki_meta": meta,
    }
