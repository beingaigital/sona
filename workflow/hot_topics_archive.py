"""Ingest hourly hot-topic JSON snapshots (from data_langgraph_hourly/) into SQLite."""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional


_DDL = """
CREATE TABLE IF NOT EXISTS hot_snapshots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    platform_id   TEXT NOT NULL,
    platform_name TEXT NOT NULL,
    title         TEXT NOT NULL,
    url           TEXT,
    mobile_url    TEXT,
    rank          INTEGER,
    hot_value     REAL,
    fetched_at    TEXT,
    fetched_date  TEXT NOT NULL,
    inserted_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_hot_platform_title_date
    ON hot_snapshots(platform_id, title, fetched_date);

CREATE INDEX IF NOT EXISTS idx_hot_date     ON hot_snapshots(fetched_date);
CREATE INDEX IF NOT EXISTS idx_hot_title    ON hot_snapshots(title);
CREATE INDEX IF NOT EXISTS idx_hot_platform ON hot_snapshots(platform_id);
"""

# Daily cross-platform aggregation view
_VIEW_DDL = """
CREATE VIEW IF NOT EXISTS hot_daily AS
SELECT
    fetched_date,
    title,
    COUNT(DISTINCT platform_id)                   AS platform_count,
    GROUP_CONCAT(DISTINCT platform_name)          AS platforms,
    MIN(rank)                                     AS best_rank,
    MAX(hot_value)                                AS peak_hot,
    MIN(fetched_at)                               AS first_seen
FROM hot_snapshots
GROUP BY fetched_date, title
ORDER BY fetched_date DESC, platform_count DESC, best_rank ASC;
"""


def _open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_DDL)
    try:
        conn.executescript(_VIEW_DDL)
    except sqlite3.OperationalError:
        pass  # view already exists
    conn.commit()
    return conn


def _parse_date(timestamp_str: str, fallback_stem: str) -> Optional[str]:
    """Return YYYY-MM-DD from an ISO timestamp string or a filename stem."""
    if timestamp_str and len(timestamp_str) >= 10:
        candidate = timestamp_str[:10]
        if candidate[4] == "-" and candidate[7] == "-":
            return candidate
    # Fallback: filename stem looks like "platform_20260320_143000"
    parts = fallback_stem.rsplit("_", 2)
    if len(parts) >= 2:
        date_part = parts[-2]
        if len(date_part) == 8 and date_part.isdigit():
            return f"{date_part[:4]}-{date_part[4:6]}-{date_part[6:8]}"
    return None


def _ingest_file(conn: sqlite3.Connection, json_path: Path) -> tuple[int, int]:
    """Upsert items from one hourly JSON file. Returns (seen, new_or_updated)."""
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        return 0, 0

    platform_id   = data.get("platform_id") or ""
    platform_name = data.get("platform_name") or platform_id
    timestamp_str = data.get("timestamp") or ""
    items = data.get("items") or []

    fetched_date = _parse_date(timestamp_str, json_path.stem)
    if not fetched_date:
        return 0, 0

    seen = len(items)
    changed = 0

    for item in items:
        title = (item.get("title") or "").strip()
        if not title:
            continue

        url        = item.get("url") or ""
        mobile_url = item.get("mobile_url") or ""
        rank       = item.get("rank")
        hot_value  = item.get("hot_value")

        try:
            conn.execute(
                """
                INSERT INTO hot_snapshots
                    (platform_id, platform_name, title, url, mobile_url,
                     rank, hot_value, fetched_at, fetched_date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(platform_id, title, fetched_date) DO UPDATE SET
                    rank = CASE
                        WHEN excluded.rank IS NOT NULL
                             AND (rank IS NULL OR excluded.rank < rank)
                        THEN excluded.rank ELSE rank END,
                    hot_value = CASE
                        WHEN excluded.hot_value IS NOT NULL
                             AND (hot_value IS NULL OR excluded.hot_value > hot_value)
                        THEN excluded.hot_value ELSE hot_value END,
                    url = CASE WHEN excluded.url != '' THEN excluded.url ELSE url END,
                    fetched_at = CASE
                        WHEN excluded.rank IS NOT NULL
                             AND (rank IS NULL OR excluded.rank < rank)
                        THEN excluded.fetched_at ELSE fetched_at END
                """,
                (platform_id, platform_name, title, url, mobile_url,
                 rank, hot_value, timestamp_str, fetched_date),
            )
            if conn.execute("SELECT changes()").fetchone()[0] > 0:
                changed += 1
        except Exception:
            pass

    conn.commit()
    return seen, changed


def scan_and_ingest(
    hourly_dir: Path,
    db_path: Path,
    days: Optional[int] = None,
    dry_run: bool = False,
) -> dict:
    if not hourly_dir.exists():
        return {"error": f"hourly dir not found: {hourly_dir}", "files": 0, "seen": 0, "inserted": 0}

    cutoff: Optional[datetime] = None
    if days is not None:
        cutoff = datetime.now() - timedelta(days=days)

    json_files: list[Path] = []
    for date_dir in sorted(hourly_dir.glob("20??????")):
        if cutoff:
            try:
                d = datetime.strptime(date_dir.name, "%Y%m%d")
                if d < cutoff:
                    continue
            except ValueError:
                continue
        for hour_dir in sorted(date_dir.glob("??")):
            json_files.extend(sorted(hour_dir.glob("*.json")))

    if dry_run:
        print(f"[dry-run] 发现 {len(json_files)} 个 JSON 文件，跳过写入")
        return {"files": len(json_files), "seen": 0, "inserted": 0, "dry_run": True}

    conn = _open_db(db_path)
    total_seen = total_inserted = 0
    for f in json_files:
        seen, ins = _ingest_file(conn, f)
        total_seen += seen
        total_inserted += ins

    # Summary stats
    row = conn.execute("SELECT COUNT(*), COUNT(DISTINCT fetched_date), COUNT(DISTINCT platform_id) FROM hot_snapshots").fetchone()
    conn.close()

    return {
        "files_processed": len(json_files),
        "seen": total_seen,
        "inserted_or_updated": total_inserted,
        "total_records": row[0],
        "days_covered": row[1],
        "platforms": row[2],
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Archive hot-topic JSON snapshots into SQLite")
    ap.add_argument(
        "--hourly-dir", default="data_langgraph_hourly",
        help="Root dir of hourly JSON files (default: data_langgraph_hourly)",
    )
    ap.add_argument(
        "--db", default="data/hot_topics.db",
        help="SQLite output path (default: data/hot_topics.db)",
    )
    ap.add_argument(
        "--days", type=int, default=None,
        help="Only import last N days (default: all history)",
    )
    ap.add_argument("--dry-run", action="store_true", help="Count files without writing")
    args = ap.parse_args(argv)

    result = scan_and_ingest(
        hourly_dir=Path(args.hourly_dir),
        db_path=Path(args.db),
        days=args.days,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
