"""DB preflight check for /event: search local SQLite archives before fetching new data.

Called before the event analysis pipeline to let the user decide whether to
re-fetch data or reuse what's already in the local databases.
"""

from __future__ import annotations

import csv
import re
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# ── Keyword extraction ────────────────────────────────────────────────────────

_STOPWORDS = {
    "分析", "研究", "报告", "舆情", "事件", "相关", "最近", "近期", "近日",
    "的", "了", "是", "在", "和", "与", "或", "被", "有", "这", "那",
    "一个", "什么", "怎么", "如何", "为什么", "今天", "昨天", "现在", "目前",
}


def extract_keywords(query: str, max_kw: int = 6) -> list[str]:
    """Extract 2–4 char n-grams from query, excluding stopwords."""
    query = re.sub(r"[^一-鿿\w]", " ", query)
    candidates: list[str] = []
    for length in (4, 3, 2):
        for i in range(len(query) - length + 1):
            chunk = query[i : i + length].strip()
            if chunk and chunk not in _STOPWORDS and not chunk.isspace():
                if not any(chunk in c for c in candidates):  # dedup substrings
                    candidates.append(chunk)
    return candidates[:max_kw]


# ── Result types ──────────────────────────────────────────────────────────────

@dataclass
class DbHit:
    db_name: str          # "netinsight" / "wechat" / "hot_topics"
    event_tag: str        # matched event or account name
    count: int
    earliest: str
    latest: str
    platforms: str
    sample_titles: list[str] = field(default_factory=list)


@dataclass
class PreflightResult:
    keywords: list[str]
    hits: list[DbHit]

    @property
    def total(self) -> int:
        return sum(h.count for h in self.hits)

    @property
    def has_data(self) -> bool:
        return self.total > 0

    def summary_lines(self) -> list[str]:
        lines = [f"关键词: {' | '.join(self.keywords)}"]
        if not self.hits:
            lines.append("本地数据库未找到相关记录")
            return lines
        for h in self.hits:
            lines.append(
                f"[{h.db_name}] 【{h.event_tag}】 {h.count} 条"
                f"  {h.earliest[:10]} ~ {h.latest[:10]}"
                f"  平台: {h.platforms}"
            )
            for t in h.sample_titles[:2]:
                lines.append(f"    · {t[:60]}")
        return lines


# ── Search functions ───────────────────────────────────────────────────────────

def _kw_where(keywords: list[str], col: str) -> tuple[str, list[str]]:
    """Build WHERE clause: title OR content LIKE each keyword (OR-joined)."""
    clauses = [f"({col} LIKE ?)" for _ in keywords]
    params = [f"%{k}%" for k in keywords]
    return " OR ".join(clauses), params


def _search_netinsight(db_path: Path, keywords: list[str]) -> list[DbHit]:
    if not db_path.exists():
        return []
    where, params = _kw_where(keywords, "title")
    # Also search event_tag itself
    tag_clause = " OR ".join(["(event_tag LIKE ?)" for _ in keywords])
    params_tag = [f"%{k}%" for k in keywords]

    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""
            SELECT event_tag,
                   COUNT(*) as cnt,
                   MIN(published_at) as earliest,
                   MAX(published_at) as latest,
                   GROUP_CONCAT(DISTINCT platform_name) as platforms
            FROM netinsight_articles
            WHERE ({where}) OR ({tag_clause})
            GROUP BY event_tag
            ORDER BY cnt DESC
            LIMIT 5
            """,
            params + params_tag,
        ).fetchall()

        hits = []
        for r in rows:
            # Sample titles
            samples = conn.execute(
                f"""
                SELECT title FROM netinsight_articles
                WHERE event_tag = ? AND ({where})
                  AND title IS NOT NULL AND title != ''
                ORDER BY published_at DESC LIMIT 3
                """,
                [r["event_tag"]] + params,
            ).fetchall()
            hits.append(DbHit(
                db_name="netinsight",
                event_tag=r["event_tag"],
                count=r["cnt"],
                earliest=str(r["earliest"] or ""),
                latest=str(r["latest"] or ""),
                platforms=str(r["platforms"] or ""),
                sample_titles=[s["title"] for s in samples],
            ))
        conn.close()
        return hits
    except Exception:
        return []


def _search_wechat(db_path: Path, keywords: list[str]) -> list[DbHit]:
    if not db_path.exists():
        return []
    where_t, params_t = _kw_where(keywords, "title")
    where_s, params_s = _kw_where(keywords, "summary")
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""
            SELECT account_name,
                   COUNT(*) as cnt,
                   MIN(published_at) as earliest,
                   MAX(published_at) as latest
            FROM wechat_articles
            WHERE ({where_t}) OR ({where_s})
            GROUP BY account_name
            ORDER BY cnt DESC LIMIT 3
            """,
            params_t + params_s,
        ).fetchall()
        hits = []
        for r in rows:
            samples = conn.execute(
                f"SELECT title FROM wechat_articles WHERE account_name = ? AND ({where_t}) LIMIT 3",
                [r["account_name"]] + params_t,
            ).fetchall()
            hits.append(DbHit(
                db_name="wechat",
                event_tag=r["account_name"],
                count=r["cnt"],
                earliest=str(r["earliest"] or ""),
                latest=str(r["latest"] or ""),
                platforms="微信公众号",
                sample_titles=[s["title"] for s in samples],
            ))
        conn.close()
        return hits
    except Exception:
        return []


def _search_hot_topics(db_path: Path, keywords: list[str]) -> list[DbHit]:
    if not db_path.exists():
        return []
    where, params = _kw_where(keywords, "title")
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""
            SELECT fetched_date,
                   COUNT(*) as cnt,
                   GROUP_CONCAT(DISTINCT platform_id) as platforms
            FROM hot_snapshots
            WHERE {where}
            GROUP BY fetched_date
            ORDER BY fetched_date DESC LIMIT 5
            """,
            params,
        ).fetchall()
        if not rows:
            conn.close()
            return []
        total = sum(r["cnt"] for r in rows)
        sample_rows = conn.execute(
            f"SELECT title FROM hot_snapshots WHERE {where} ORDER BY fetched_date DESC LIMIT 3",
            params,
        ).fetchall()
        conn.close()
        return [DbHit(
            db_name="hot_topics",
            event_tag=f"热榜记录({rows[-1]['fetched_date'][:10]}~{rows[0]['fetched_date'][:10]})",
            count=total,
            earliest=rows[-1]["fetched_date"],
            latest=rows[0]["fetched_date"],
            platforms=rows[0]["platforms"] or "",
            sample_titles=[r["title"] for r in sample_rows],
        )]
    except Exception:
        return []


def check(
    query: str,
    project_root: Optional[Path] = None,
) -> PreflightResult:
    """Search all local DBs for query-related records."""
    root = project_root or Path(".")
    data_dir = root / "data"

    keywords = extract_keywords(query)
    if not keywords:
        return PreflightResult(keywords=[], hits=[])

    hits: list[DbHit] = []
    hits += _search_netinsight(data_dir / "netinsight.db", keywords)
    hits += _search_wechat(data_dir / "wechat_archive.db", keywords)
    hits += _search_hot_topics(data_dir / "hot_topics.db", keywords)

    # Sort by count desc
    hits.sort(key=lambda h: -h.count)
    return PreflightResult(keywords=keywords, hits=hits)


# ── Export to pipeline-compatible CSV ─────────────────────────────────────────

_PIPELINE_FIELDS = [
    "id", "标题", "内容", "作者", "平台", "发布时间", "发布时间戳",
    "URL", "情感", "评论数", "转发数", "点赞数", "来源", "IP属地",
    "命中关键词", "行业类型",
]


def export_to_csv(
    hit: DbHit,
    query: str,
    output_path: Optional[Path] = None,
    project_root: Optional[Path] = None,
    limit: int = 5000,
) -> Path:
    """Export DB records matching hit.event_tag to a CSV the pipeline can consume."""
    root = project_root or Path(".")
    data_dir = root / "data"
    keywords = extract_keywords(query)

    if output_path is None:
        safe_tag = re.sub(r"[^\w一-鿿]", "_", hit.event_tag)[:30]
        output_path = Path(tempfile.mkdtemp()) / f"db_export_{safe_tag}.csv"

    if hit.db_name == "netinsight":
        _export_netinsight(data_dir / "netinsight.db", hit.event_tag, keywords, output_path, limit)
    elif hit.db_name == "wechat":
        _export_wechat(data_dir / "wechat_archive.db", hit.event_tag, keywords, output_path, limit)
    else:
        raise ValueError(f"Export not supported for db: {hit.db_name}")

    return output_path


def _export_netinsight(db_path: Path, event_tag: str, keywords: list[str], out: Path, limit: int) -> None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    where, params = _kw_where(keywords, "title")
    rows = conn.execute(
        f"""
        SELECT * FROM netinsight_articles
        WHERE event_tag = ? AND ({where})
        ORDER BY published_at DESC LIMIT ?
        """,
        [event_tag] + params + [limit],
    ).fetchall()
    conn.close()

    with open(out, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=_PIPELINE_FIELDS)
        writer.writeheader()
        for r in rows:
            writer.writerow({
                "id":        r["id"],
                "标题":      r["title"] or "",
                "内容":      r["content"] or "",
                "作者":      r["author"] or "",
                "平台":      r["platform_name"] or "",
                "发布时间":  r["published_at"] or "",
                "发布时间戳": "",
                "URL":       r["url"] or "",
                "情感":      r["sentiment"] or "中性",
                "评论数":    r["comments"] or 0,
                "转发数":    r["reposts"] or 0,
                "点赞数":    r["likes"] or 0,
                "来源":      r["source_account"] or "",
                "IP属地":    r["ip_location"] or "",
                "命中关键词": r["matched_keywords"] or "",
                "行业类型":  r["industry_type"] or "",
            })


def _export_wechat(db_path: Path, account_name: str, keywords: list[str], out: Path, limit: int) -> None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    where, params = _kw_where(keywords, "title")
    rows = conn.execute(
        f"""
        SELECT * FROM wechat_articles
        WHERE account_name = ? AND ({where})
        ORDER BY published_at DESC LIMIT ?
        """,
        [account_name] + params + [limit],
    ).fetchall()
    conn.close()

    with open(out, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=_PIPELINE_FIELDS)
        writer.writeheader()
        for r in rows:
            writer.writerow({
                "id":        r["url"] or r["id"],
                "标题":      r["title"] or "",
                "内容":      r["content"] or r["summary"] or "",
                "作者":      r["author"] or "",
                "平台":      "微信",
                "发布时间":  r["published_at"] or "",
                "发布时间戳": "",
                "URL":       r["url"] or "",
                "情感":      "中性",
                "评论数":    0,
                "转发数":    0,
                "点赞数":    0,
                "来源":      r["account_name"] or "",
                "IP属地":    "",
                "命中关键词": "",
                "行业类型":  "",
            })
