"""Import NetInsight (TRS 网察) data into SQLite.

Supports:
  - Netinsight CSV exports (netinsight_多平台_汇总_*.csv)
  - TRS XLS/XLSX 稿件列表 exports
  - Batch sandbox import
  - Drop-folder watch (data/import_inbox/)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Optional

# ── Schema ────────────────────────────────────────────────────────────────────

_DDL = """
CREATE TABLE IF NOT EXISTS netinsight_articles (
    id               TEXT PRIMARY KEY,
    title            TEXT,
    content          TEXT,
    author           TEXT,
    platform_name    TEXT,
    source_account   TEXT,
    channel          TEXT,
    published_at     TEXT,
    original_account TEXT,
    original_url     TEXT,
    original_at      TEXT,
    url              TEXT,
    sentiment        TEXT,
    reads            INTEGER DEFAULT 0,
    comments         INTEGER DEFAULT 0,
    reposts          INTEGER DEFAULT 0,
    likes            INTEGER DEFAULT 0,
    ip_location      TEXT,
    matched_keywords TEXT,
    industry_type    TEXT,
    event_tag        TEXT NOT NULL,
    sandbox_id       TEXT,
    source_format    TEXT,
    imported_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_netinsight_url
    ON netinsight_articles(url) WHERE url IS NOT NULL AND url != '';

CREATE INDEX IF NOT EXISTS idx_ni_event     ON netinsight_articles(event_tag);
CREATE INDEX IF NOT EXISTS idx_ni_platform  ON netinsight_articles(platform_name);
CREATE INDEX IF NOT EXISTS idx_ni_published ON netinsight_articles(published_at);
CREATE INDEX IF NOT EXISTS idx_ni_sentiment ON netinsight_articles(sentiment);
"""

_VIEW_DDL = """
CREATE VIEW IF NOT EXISTS netinsight_summary AS
SELECT
    event_tag,
    platform_name,
    sentiment,
    COUNT(*)                                  AS cnt,
    SUM(reads)                                AS total_reads,
    SUM(comments)                             AS total_comments,
    SUM(reposts)                              AS total_reposts,
    SUM(likes)                                AS total_likes,
    MIN(published_at)                         AS earliest,
    MAX(published_at)                         AS latest
FROM netinsight_articles
GROUP BY event_tag, platform_name, sentiment
ORDER BY event_tag, cnt DESC;
"""

# ── Platform normalisation ─────────────────────────────────────────────────────
# Map TRS XLS 渠道 values to standard names used in CSV 平台
_CHANNEL_MAP = {
    "微博":   "微博",
    "微信":   "微信",
    "头条":   "自媒体号",
    "今日头条": "自媒体号",
    "抖音":   "短视频",
    "快手":   "短视频",
    "视频":   "视频",
    "b站":    "视频",
    "bilibili": "视频",
    "新闻":   "新闻网站",
    "网站":   "新闻网站",
    "app":    "新闻app",
    "客户端":  "新闻app",
    "twitter": "Twitter",
    "推特":    "Twitter",
    "facebook": "境外平台",
    "youtube": "境外平台",
}

def _normalize_platform(raw: str) -> str:
    if not raw:
        return ""
    low = raw.lower().strip()
    for k, v in _CHANNEL_MAP.items():
        if k in low:
            return v
    return raw.strip()

# ── DB helpers ─────────────────────────────────────────────────────────────────

def _open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_DDL)
    try:
        conn.executescript(_VIEW_DDL)
    except sqlite3.OperationalError:
        pass
    conn.commit()
    return conn


def _safe_int(val) -> int:
    try:
        return int(str(val).strip()) if str(val).strip() not in ("", "nan") else 0
    except (ValueError, TypeError):
        return 0


def _make_id(url: str, title: str, published_at: str) -> str:
    """Generate a stable ID when TRS id is absent (XLS files)."""
    raw = f"{url}|{title}|{published_at}"
    return "xls_" + hashlib.md5(raw.encode()).hexdigest()


def _upsert(conn: sqlite3.Connection, rec: dict) -> bool:
    """Insert or update one record. Returns True if new/changed."""
    conn.execute(
        """
        INSERT INTO netinsight_articles
            (id, title, content, author, platform_name, source_account, channel,
             published_at, original_account, original_url, original_at,
             url, sentiment, reads, comments, reposts, likes,
             ip_location, matched_keywords, industry_type,
             event_tag, sandbox_id, source_format)
        VALUES
            (:id,:title,:content,:author,:platform_name,:source_account,:channel,
             :published_at,:original_account,:original_url,:original_at,
             :url,:sentiment,:reads,:comments,:reposts,:likes,
             :ip_location,:matched_keywords,:industry_type,
             :event_tag,:sandbox_id,:source_format)
        ON CONFLICT(id) DO UPDATE SET
            reads    = MAX(excluded.reads,    reads),
            comments = MAX(excluded.comments, comments),
            reposts  = MAX(excluded.reposts,  reposts),
            likes    = MAX(excluded.likes,    likes)
        """,
        rec,
    )
    return conn.execute("SELECT changes()").fetchone()[0] > 0

# ── CSV importer (netinsight_多平台_汇总) ──────────────────────────────────────

def import_csv(
    csv_path: Path,
    db_path: Path,
    event_tag: str,
    sandbox_id: Optional[str] = None,
) -> dict:
    if not csv_path.exists():
        return {"error": f"文件不存在: {csv_path}"}

    if sandbox_id is None:
        for part in csv_path.parts:
            if len(part) == 36 and part.count("-") == 4:
                sandbox_id = part
                break

    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    conn = _open_db(db_path)
    inserted = skipped = 0

    for row in rows:
        trs_id = (row.get("id") or "").strip()
        url    = (row.get("URL") or "").strip()
        title  = (row.get("标题") or "").strip()
        pub_at = (row.get("发布时间") or "").strip()

        if not trs_id:
            skipped += 1
            continue

        rec = {
            "id":               trs_id,
            "title":            title,
            "content":          (row.get("内容") or "").strip() or None,
            "author":           (row.get("作者") or "").strip() or None,
            "platform_name":    (row.get("平台") or "").strip() or None,
            "source_account":   (row.get("来源") or "").strip() or None,
            "channel":          None,
            "published_at":     pub_at or None,
            "original_account": None,
            "original_url":     None,
            "original_at":      None,
            "url":              url or None,
            "sentiment":        (row.get("情感") or "").strip() or None,
            "reads":            0,
            "comments":         _safe_int(row.get("评论数", 0)),
            "reposts":          _safe_int(row.get("转发数", 0)),
            "likes":            _safe_int(row.get("点赞数", 0)),
            "ip_location":      (row.get("IP属地") or "").strip() or None,
            "matched_keywords": (row.get("命中关键词") or "").strip() or None,
            "industry_type":    (row.get("行业类型") or "").strip() or None,
            "event_tag":        event_tag,
            "sandbox_id":       sandbox_id,
            "source_format":    "netinsight_csv",
        }

        try:
            changed = _upsert(conn, rec)
            if changed:
                inserted += 1
            else:
                skipped += 1
        except sqlite3.IntegrityError:
            skipped += 1

    conn.commit()
    conn.close()
    return {"rows_read": len(rows), "inserted": inserted, "skipped": skipped}

# ── XLS importer (TRS 稿件列表) ───────────────────────────────────────────────

def import_xls(
    xls_path: Path,
    db_path: Path,
    event_tag: str,
) -> dict:
    try:
        import pandas as pd
    except ImportError:
        return {"error": "pandas not installed"}

    if not xls_path.exists():
        return {"error": f"文件不存在: {xls_path}"}

    engine = "xlrd" if xls_path.suffix.lower() == ".xls" else "openpyxl"
    try:
        df = pd.read_excel(xls_path, engine=engine, dtype=str)
    except Exception as e:
        return {"error": str(e)}

    df = df.fillna("")

    conn = _open_db(db_path)
    inserted = skipped = 0

    for _, row in df.iterrows():
        title  = str(row.get("标题", "")).strip()
        url    = str(row.get("文章链接", "")).strip()
        pub_at = str(row.get("发布时间", "")).strip()

        if not url and not title:
            skipped += 1
            continue

        rec_id = _make_id(url, title, pub_at)

        # 正文：优先「正文」列，否则「原发内容」
        content = str(row.get("正文", "") or row.get("原发内容", "")).strip() or None

        platform_raw = str(row.get("渠道", "")).strip()

        rec = {
            "id":               rec_id,
            "title":            title or None,
            "content":          content,
            "author":           str(row.get("发布媒体", "")).strip() or None,
            "platform_name":    _normalize_platform(platform_raw),
            "source_account":   str(row.get("发布媒体", "")).strip() or None,
            "channel":          str(row.get("频道", "")).strip() or None,
            "published_at":     pub_at or None,
            "original_account": str(row.get("原发账号", "")).strip() or None,
            "original_url":     str(row.get("原发链接", "")).strip() or None,
            "original_at":      str(row.get("原发时间", "")).strip() or None,
            "url":              url or None,
            "sentiment":        None,
            "reads":            _safe_int(row.get("阅读", 0)),
            "comments":         _safe_int(row.get("评论", 0)),
            "reposts":          _safe_int(row.get("转发", 0)),
            "likes":            _safe_int(row.get("点赞", 0)),
            "ip_location":      None,
            "matched_keywords": None,
            "industry_type":    None,
            "event_tag":        event_tag,
            "sandbox_id":       None,
            "source_format":    "trs_xls",
        }

        try:
            changed = _upsert(conn, rec)
            if changed:
                inserted += 1
            else:
                skipped += 1
        except sqlite3.IntegrityError:
            skipped += 1

    conn.commit()
    conn.close()
    return {"rows_read": len(df), "inserted": inserted, "skipped": skipped}

# ── Sandbox batch import ───────────────────────────────────────────────────────

# Canonical event_tag map: keyword → tag
_EVENT_TAG_MAP = {
    "美伊":      "美伊战争信息战认知战",
    "信息战":    "美伊战争信息战认知战",
    "认知战":    "美伊战争信息战认知战",
    "迪士尼":    "上海迪士尼劝烟冲突",
    "迪斯尼":    "上海迪士尼劝烟冲突",
    "oppo":      "OPPO母亲节广告争议",
    "OPPO":      "OPPO母亲节广告争议",
    "母亲节":    "OPPO母亲节广告争议",
    "鹅腿":      "鹅腿阿姨鸭腿争议",
    "12306":     "12306家长孩子相隔车厢",
    "家长和孩子": "12306家长孩子相隔车厢",
    "余祖俊":    "北京交大校长余祖俊事件",
    "北京交通大学": "北京交大校长余祖俊事件",
    "熊孩子":    "高铁大学生斥责熊孩子",
    "大学生":    "高铁大学生斥责熊孩子",
    "高铁":      "高铁/绿皮车禁烟",
    "绿皮":      "高铁/绿皮车禁烟",
    "禁烟":      "高铁/绿皮车禁烟",
    "普速列车":  "高铁/绿皮车禁烟",
    "站台":      "高铁/绿皮车禁烟",
    "熊猫":      "广州长隆熊猫健康舆情",
    "大熊猫":    "广州长隆熊猫健康舆情",
    "娜塔莎":    "解压玩具娜塔莎争议",
    "解压":      "解压玩具娜塔莎争议",
}

# Events to skip (test/debug/low quality)
_SKIP_PATTERNS = [
    r"^debug",
    r"^test",
    r"^tmp",
    r"^kw_test",
    r"^smoke_adv",
    r"^step1_",
    r"^report-check",
    r"^sentiment_rejudge",
    r"^test-",
]


def _classify_event(dir_name: str) -> Optional[str]:
    for pat in _SKIP_PATTERNS:
        if re.match(pat, dir_name, re.I):
            return None
    for kw, tag in _EVENT_TAG_MAP.items():
        if kw.lower() in dir_name.lower():
            return tag
    return None


def _extract_uuid8(dir_name: str) -> Optional[str]:
    m = re.search(r"_任务([0-9a-f]{8})", dir_name)
    if m:
        return m.group(1)
    m = re.search(r"([0-9a-f]{8})-[0-9a-f]{4}-", dir_name)
    if m:
        return m.group(1)
    return None


def batch_import_sandbox(
    sandbox_dir: Path,
    db_path: Path,
    min_rows: int = 200,
    dry_run: bool = False,
) -> dict:
    """Import all qualifying sandbox events. Deduplicates by URL across runs."""
    # Only consider directories with Chinese characters (named runs, not UUID shadows)
    named_dirs = [
        d for d in sandbox_dir.iterdir()
        if d.is_dir() and re.search(r"[一-鿿]", d.name)
    ]

    # Find CSV files; group by uuid8 to handle duplicate named dirs
    uuid_to_best: dict[str, tuple] = {}
    for d in sorted(named_dirs):
        csvs = list(d.glob("过程文件/netinsight_多平台_汇总_*.csv"))
        if not csvs:
            continue
        uid = _extract_uuid8(d.name) or d.name[:8]
        tag = _classify_event(d.name)
        if tag is None:
            continue
        try:
            with open(csvs[0], encoding="utf-8-sig") as f:
                row_count = sum(1 for _ in csv.DictReader(f))
        except Exception:
            continue
        if row_count < min_rows:
            continue
        # Keep highest row-count version per uuid
        if uid not in uuid_to_best or row_count > uuid_to_best[uid][0]:
            uuid_to_best[uid] = (row_count, csvs[0], tag, d.name)

    plan = sorted(uuid_to_best.values(), key=lambda x: x[2])  # sort by tag

    if dry_run:
        print(f"[dry-run] {len(plan)} 个合格 sandbox 将被导入：")
        for rows, path, tag, dname in plan:
            print(f"  [{rows:4d}条] 【{tag}】 {dname[:50]}")
        return {"plan_count": len(plan), "dry_run": True}

    conn = _open_db(db_path)
    conn.close()

    totals: dict[str, dict] = {}
    for row_count, csv_path, tag, dname in plan:
        sandbox_id = None
        m = re.search(r"_任务([0-9a-f]{8})", dname)
        if m:
            sandbox_id = m.group(1)
        result = import_csv(csv_path, db_path, tag, sandbox_id)
        if tag not in totals:
            totals[tag] = {"inserted": 0, "skipped": 0, "files": 0}
        totals[tag]["inserted"] += result.get("inserted", 0)
        totals[tag]["skipped"]  += result.get("skipped", 0)
        totals[tag]["files"]    += 1
        print(f"  ✓ [{tag}] {result['inserted']}条新增  {dname[:40]}")

    # Final DB stats
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT event_tag) FROM netinsight_articles"
    ).fetchone()
    conn.close()

    return {
        "by_event": totals,
        "db_total": row[0],
        "db_events": row[1],
    }

# ── Drop-folder processor ──────────────────────────────────────────────────────

def process_inbox(
    inbox_dir: Path,
    db_path: Path,
    default_event_tag: Optional[str] = None,
) -> dict:
    """Process all CSV/XLS/XLSX files in inbox_dir.

    Each file should either:
    - Be named  <event_tag>__<anything>.csv/xls/xlsx  (double underscore separator)
    - Or sit in a subfolder named after the event_tag
    """
    if not inbox_dir.exists():
        inbox_dir.mkdir(parents=True)
        return {"message": f"Inbox 已创建: {inbox_dir}，请把文件放入后重新运行"}

    results = []
    for f in sorted(inbox_dir.rglob("*")):
        if f.suffix.lower() not in (".csv", ".xls", ".xlsx"):
            continue
        if f.name.startswith("."):
            continue

        # Determine event_tag: from filename, parent folder, or default
        if "__" in f.stem:
            tag = f.stem.split("__")[0].strip()
        elif f.parent != inbox_dir and re.search(r"[一-鿿]", f.parent.name):
            tag = f.parent.name
        elif default_event_tag:
            tag = default_event_tag
        else:
            print(f"  ⚠ 跳过（无法确定 event_tag）: {f.name}")
            continue

        if f.suffix.lower() == ".csv":
            r = import_csv(f, db_path, tag)
        else:
            r = import_xls(f, db_path, tag)

        r["file"] = f.name
        r["event_tag"] = tag
        results.append(r)
        print(f"  ✓ [{tag}] {r.get('inserted',0)}条新增  {f.name}")

    return {"processed": len(results), "detail": results}

# ── CLI ────────────────────────────────────────────────────────────────────────

def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="NetInsight data archiver")
    sub = ap.add_subparsers(dest="cmd")

    # csv subcommand
    p_csv = sub.add_parser("csv", help="Import single netinsight CSV")
    p_csv.add_argument("file")
    p_csv.add_argument("--event-tag", required=True)
    p_csv.add_argument("--db", default="data/netinsight.db")
    p_csv.add_argument("--dry-run", action="store_true")

    # xls subcommand
    p_xls = sub.add_parser("xls", help="Import single TRS XLS/XLSX")
    p_xls.add_argument("file")
    p_xls.add_argument("--event-tag", required=True)
    p_xls.add_argument("--db", default="data/netinsight.db")

    # batch subcommand
    p_batch = sub.add_parser("batch", help="Batch import sandbox events")
    p_batch.add_argument("--sandbox", default="sandbox")
    p_batch.add_argument("--db", default="data/netinsight.db")
    p_batch.add_argument("--min-rows", type=int, default=200)
    p_batch.add_argument("--dry-run", action="store_true")

    # inbox subcommand
    p_inbox = sub.add_parser("inbox", help="Process drop-folder (data/import_inbox/)")
    p_inbox.add_argument("--inbox", default="data/import_inbox")
    p_inbox.add_argument("--db", default="data/netinsight.db")
    p_inbox.add_argument("--event-tag", default=None)

    args = ap.parse_args(argv)

    if args.cmd == "csv":
        r = import_csv(Path(args.file), Path(args.db), args.event_tag)
    elif args.cmd == "xls":
        r = import_xls(Path(args.file), Path(args.db), args.event_tag)
    elif args.cmd == "batch":
        r = batch_import_sandbox(
            Path(args.sandbox), Path(args.db),
            min_rows=args.min_rows, dry_run=args.dry_run,
        )
    elif args.cmd == "inbox":
        r = process_inbox(Path(args.inbox), Path(args.db), args.event_tag)
    else:
        ap.print_help()
        return 1

    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if "error" not in r else 1


if __name__ == "__main__":
    raise SystemExit(main())
