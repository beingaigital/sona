"""Archive WeChat Official Account feed items into SQLite or Postgres.

The importer is intentionally feed-first. Tools such as WeWe RSS and WeRss can
expose Official Account updates as RSS/Atom/JSON feeds, which is much more
stable than teaching the core Sona workflow to crawl WeChat directly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree

import requests


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SQLITE_PATH = PROJECT_ROOT / "data" / "wechat_archive.db"
DEFAULT_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class FeedSource:
    """A single feed endpoint exported by WeWe RSS, WeRss, or RSSHub-like tools."""

    account_name: str
    feed_url: str
    source_type: str = "feed"
    source_id: str = ""


@dataclass(frozen=True)
class ArticleItem:
    """Normalized article fields persisted by the archive store."""

    account_name: str
    title: str
    url: str
    published_at: Optional[str] = None
    author: str = ""
    summary: str = ""
    content: str = ""
    cover_url: str = ""
    source_url: str = ""
    source_type: str = "feed"
    raw: Optional[dict[str, Any]] = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_datetime(value: Any) -> Optional[str]:
    """Best-effort conversion to ISO 8601 UTC-ish text."""

    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(microsecond=0).isoformat()
        except Exception:
            return str(value)

    text = str(value).strip()
    if not text:
        return None

    if text.isdigit():
        return parse_datetime(int(text))

    normalized = text.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized).replace(microsecond=0).isoformat()
    except Exception:
        pass

    try:
        return parsedate_to_datetime(text).replace(microsecond=0).isoformat()
    except Exception:
        return text


def strip_html(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", text).strip()


def stable_article_id(url: str, title: str, published_at: Optional[str]) -> str:
    key = "|".join([url.strip(), title.strip(), published_at or ""])
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def wechat_identity_from_url(url: str) -> dict[str, str]:
    """Extract stable WeChat URL parts when available."""

    parsed = urlparse(url or "")
    query = parse_qs(parsed.query)
    fields = {}
    for key in ("__biz", "mid", "idx", "sn"):
        if query.get(key):
            fields[key] = query[key][0]
    return fields


class ArchiveStore:
    """Small DB-API wrapper for SQLite and optional Postgres."""

    def __init__(self, database_url: Optional[str] = None) -> None:
        self.database_url = database_url or f"sqlite:///{DEFAULT_SQLITE_PATH}"
        self.is_postgres = self.database_url.startswith(("postgresql://", "postgres://"))
        if self.is_postgres:
            try:
                import psycopg  # type: ignore
            except ImportError as exc:
                raise RuntimeError(
                    "Postgres archive requires psycopg. Install it with: "
                    "python -m pip install 'psycopg[binary]>=3.2'"
                ) from exc
            self._psycopg = psycopg
        else:
            self._psycopg = None
            if self.database_url.startswith("sqlite:///"):
                raw_path = self.database_url.removeprefix("sqlite:///")
            elif "://" not in self.database_url:
                raw_path = self.database_url
            else:
                raise ValueError(f"Unsupported database URL: {self.database_url}")
            self.sqlite_path = Path(raw_path).expanduser()
            if not self.sqlite_path.is_absolute():
                self.sqlite_path = (PROJECT_ROOT / self.sqlite_path).resolve()
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_schema()

    @property
    def placeholder(self) -> str:
        return "%s" if self.is_postgres else "?"

    def connect(self):
        if self.is_postgres:
            return self._psycopg.connect(self.database_url)
        conn = sqlite3.connect(str(self.sqlite_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def ensure_schema(self) -> None:
        if self.is_postgres:
            ddl = """
            CREATE TABLE IF NOT EXISTS wechat_feed_sources (
                id TEXT PRIMARY KEY,
                account_name TEXT NOT NULL,
                feed_url TEXT NOT NULL UNIQUE,
                source_type TEXT NOT NULL DEFAULT 'feed',
                source_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS wechat_articles (
                id TEXT PRIMARY KEY,
                account_name TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL UNIQUE,
                source_url TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                cover_url TEXT NOT NULL DEFAULT '',
                published_at TEXT,
                fetched_at TEXT NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'feed',
                biz TEXT NOT NULL DEFAULT '',
                mid TEXT NOT NULL DEFAULT '',
                idx TEXT NOT NULL DEFAULT '',
                sn TEXT NOT NULL DEFAULT '',
                raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                is_duplicate INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_wechat_articles_account_time
                ON wechat_articles(account_name, published_at DESC);
            CREATE INDEX IF NOT EXISTS idx_wechat_articles_title
                ON wechat_articles(title);
            CREATE INDEX IF NOT EXISTS idx_wechat_articles_duplicate
                ON wechat_articles(is_duplicate);
            """
        else:
            ddl = """
            CREATE TABLE IF NOT EXISTS wechat_feed_sources (
                id TEXT PRIMARY KEY,
                account_name TEXT NOT NULL,
                feed_url TEXT NOT NULL UNIQUE,
                source_type TEXT NOT NULL DEFAULT 'feed',
                source_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS wechat_articles (
                id TEXT PRIMARY KEY,
                account_name TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL UNIQUE,
                source_url TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                cover_url TEXT NOT NULL DEFAULT '',
                published_at TEXT,
                fetched_at TEXT NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'feed',
                biz TEXT NOT NULL DEFAULT '',
                mid TEXT NOT NULL DEFAULT '',
                idx TEXT NOT NULL DEFAULT '',
                sn TEXT NOT NULL DEFAULT '',
                raw_json TEXT NOT NULL DEFAULT '{}',
                is_duplicate INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_wechat_articles_account_time
                ON wechat_articles(account_name, published_at DESC);
            CREATE INDEX IF NOT EXISTS idx_wechat_articles_title
                ON wechat_articles(title);
            CREATE INDEX IF NOT EXISTS idx_wechat_articles_duplicate
                ON wechat_articles(is_duplicate);
            """
        with self.connect() as conn:
            conn.execute("BEGIN" if self.is_postgres else "BEGIN")
            for statement in [s.strip() for s in ddl.split(";") if s.strip()]:
                conn.execute(statement)
            conn.commit()

    def upsert_source(self, source: FeedSource) -> None:
        now = utc_now_iso()
        sid = hashlib.sha256(source.feed_url.encode("utf-8")).hexdigest()
        if self.is_postgres:
            sql = """
            INSERT INTO wechat_feed_sources (id, account_name, feed_url, source_type, source_id, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (feed_url) DO UPDATE SET
                account_name = EXCLUDED.account_name,
                source_type = EXCLUDED.source_type,
                source_id = EXCLUDED.source_id,
                updated_at = EXCLUDED.updated_at
            """
        else:
            sql = """
            INSERT INTO wechat_feed_sources (id, account_name, feed_url, source_type, source_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(feed_url) DO UPDATE SET
                account_name = excluded.account_name,
                source_type = excluded.source_type,
                source_id = excluded.source_id,
                updated_at = excluded.updated_at
            """
        with self.connect() as conn:
            conn.execute(sql, (sid, source.account_name, source.feed_url, source.source_type, source.source_id, now, now))
            conn.commit()

    def upsert_article(self, item: ArticleItem) -> bool:
        ident = wechat_identity_from_url(item.url)
        raw_json = json.dumps(item.raw or {}, ensure_ascii=False)
        values = (
            stable_article_id(item.url, item.title, item.published_at),
            item.account_name,
            item.title,
            item.url,
            item.source_url,
            item.author,
            item.summary,
            item.content,
            item.cover_url,
            item.published_at,
            utc_now_iso(),
            item.source_type,
            ident.get("__biz", ""),
            ident.get("mid", ""),
            ident.get("idx", ""),
            ident.get("sn", ""),
            raw_json,
        )

        if self.is_postgres:
            sql = """
            INSERT INTO wechat_articles (
                id, account_name, title, url, source_url, author, summary, content, cover_url,
                published_at, fetched_at, source_type, biz, mid, idx, sn, raw_json
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (url) DO UPDATE SET
                account_name = EXCLUDED.account_name,
                title = EXCLUDED.title,
                source_url = EXCLUDED.source_url,
                author = EXCLUDED.author,
                summary = EXCLUDED.summary,
                content = EXCLUDED.content,
                cover_url = EXCLUDED.cover_url,
                published_at = EXCLUDED.published_at,
                fetched_at = EXCLUDED.fetched_at,
                source_type = EXCLUDED.source_type,
                biz = EXCLUDED.biz,
                mid = EXCLUDED.mid,
                idx = EXCLUDED.idx,
                sn = EXCLUDED.sn,
                raw_json = EXCLUDED.raw_json
            """
        else:
            sql = """
            INSERT INTO wechat_articles (
                id, account_name, title, url, source_url, author, summary, content, cover_url,
                published_at, fetched_at, source_type, biz, mid, idx, sn, raw_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                account_name = excluded.account_name,
                title = excluded.title,
                source_url = excluded.source_url,
                author = excluded.author,
                summary = excluded.summary,
                content = excluded.content,
                cover_url = excluded.cover_url,
                published_at = excluded.published_at,
                fetched_at = excluded.fetched_at,
                source_type = excluded.source_type,
                biz = excluded.biz,
                mid = excluded.mid,
                idx = excluded.idx,
                sn = excluded.sn,
                raw_json = excluded.raw_json
            """

        with self.connect() as conn:
            before = conn.execute(
                f"SELECT id FROM wechat_articles WHERE url = {self.placeholder}",
                (item.url,),
            ).fetchone()
            conn.execute(sql, values)
            # 跨账号重复标记：同标题在 24 小时内被不同账号发过，后发的标为 is_duplicate=1
            if before is None and item.published_at:
                existing = conn.execute(
                    f"""SELECT id FROM wechat_articles
                        WHERE title = {self.placeholder}
                          AND account_name != {self.placeholder}
                          AND published_at IS NOT NULL
                          AND ABS(
                            CAST(strftime('%s', published_at) AS INTEGER) -
                            CAST(strftime('%s', {self.placeholder}) AS INTEGER)
                          ) < 86400
                          AND url != {self.placeholder}
                        LIMIT 1""",
                    (item.title, item.account_name, item.published_at, item.url),
                ).fetchone()
                if existing:
                    conn.execute(
                        f"UPDATE wechat_articles SET is_duplicate = 1 WHERE url = {self.placeholder}",
                        (item.url,),
                    )
            conn.commit()
        return before is None

    def search(self, keyword: str, account_name: Optional[str] = None, limit: int = 20) -> list[dict[str, Any]]:
        params: list[Any] = [f"%{keyword}%", f"%{keyword}%"]
        sql = "SELECT account_name, title, url, published_at, summary FROM wechat_articles WHERE (title LIKE {p} OR content LIKE {p})"
        sql = sql.format(p=self.placeholder)
        if account_name:
            sql += f" AND account_name = {self.placeholder}"
            params.append(account_name)
        sql += f" ORDER BY COALESCE(published_at, fetched_at) DESC LIMIT {self.placeholder}"
        params.append(limit)
        with self.connect() as conn:
            cursor = conn.execute(sql, tuple(params))
            rows = cursor.fetchall()
            columns = [col.name for col in cursor.description] if self.is_postgres else []
        return [dict(zip(columns, row)) if self.is_postgres else dict(row) for row in rows]


def load_sources(raw: Optional[str]) -> list[FeedSource]:
    """Parse feed source config from env text or a JSON file path."""

    if not raw:
        raw = os.environ.get("WECHAT_ARCHIVE_FEEDS", "")
    raw = (raw or "").strip()
    if not raw:
        return []

    path = Path(raw).expanduser()
    if path.exists():
        raw = path.read_text(encoding="utf-8")

    if raw.startswith("["):
        items = json.loads(raw)
        return [
            FeedSource(
                account_name=str(item["account_name"]).strip(),
                feed_url=str(item["feed_url"]).strip(),
                source_type=str(item.get("source_type") or "feed").strip(),
                source_id=str(item.get("source_id") or "").strip(),
            )
            for item in items
        ]

    sources = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        if "|" not in item:
            raise ValueError("Feed config items must be 'account_name|feed_url' when not using JSON.")
        account_name, feed_url = item.split("|", 1)
        sources.append(FeedSource(account_name=account_name.strip(), feed_url=feed_url.strip()))
    return sources


def fetch_feed(url: str, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> tuple[str, str]:
    headers = {
        "User-Agent": "SonaWeChatArchive/0.1 (+https://github.com; feed archival)",
        "Accept": "application/feed+json, application/json, application/rss+xml, application/atom+xml, text/xml;q=0.9, */*;q=0.8",
    }
    response = requests.get(url, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.text, response.headers.get("content-type", "")


def _first_text(parent: ElementTree.Element, names: Iterable[str]) -> str:
    for name in names:
        found = parent.find(name)
        if found is not None and found.text:
            return found.text.strip()
    return ""


def _xml_text_by_localname(parent: ElementTree.Element, localnames: Iterable[str]) -> str:
    wanted = set(localnames)
    for child in parent.iter():
        local = child.tag.rsplit("}", 1)[-1]
        if local in wanted and child.text:
            return child.text.strip()
    return ""


def parse_rss_or_atom(account_name: str, text: str, source_type: str = "feed") -> list[ArticleItem]:
    root = ElementTree.fromstring(text.encode("utf-8"))
    items: list[ArticleItem] = []

    if root.tag.endswith("feed"):
        entries = [el for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "entry"]
        for entry in entries:
            link = ""
            for child in entry:
                if child.tag.rsplit("}", 1)[-1] == "link":
                    href = child.attrib.get("href")
                    if href:
                        link = href
                        break
            title = _xml_text_by_localname(entry, ("title",))
            if not title or not link:
                continue
            content = _xml_text_by_localname(entry, ("content", "encoded", "description", "summary"))
            items.append(
                ArticleItem(
                    account_name=account_name,
                    title=title,
                    url=link,
                    published_at=parse_datetime(_xml_text_by_localname(entry, ("published", "updated", "pubDate"))),
                    author=_xml_text_by_localname(entry, ("name", "author")),
                    summary=strip_html(_xml_text_by_localname(entry, ("summary", "description"))),
                    content=content,
                    source_type=source_type,
                    raw={"format": "atom"},
                )
            )
        return items

    for item in root.findall(".//item"):
        title = _first_text(item, ("title",))
        link = _first_text(item, ("link", "guid"))
        if not title or not link:
            continue
        description = _xml_text_by_localname(item, ("description", "summary"))
        content = _xml_text_by_localname(item, ("encoded", "content")) or description
        cover = ""
        for child in item.iter():
            local = child.tag.rsplit("}", 1)[-1]
            if local in {"enclosure", "content", "thumbnail"}:
                cover = child.attrib.get("url") or cover
        items.append(
            ArticleItem(
                account_name=account_name,
                title=title,
                url=link,
                published_at=parse_datetime(_xml_text_by_localname(item, ("pubDate", "published", "updated"))),
                author=_xml_text_by_localname(item, ("creator", "author")),
                summary=strip_html(description),
                content=content,
                cover_url=cover,
                source_type=source_type,
                raw={"format": "rss"},
            )
        )
    return items


def parse_json_feed(account_name: str, text: str, source_type: str = "feed") -> list[ArticleItem]:
    data = json.loads(text)
    raw_items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(raw_items, list):
        raise ValueError("JSON feed must be an array or contain an 'items' array.")

    items = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or raw.get("name") or "").strip()
        url = str(raw.get("url") or raw.get("link") or raw.get("external_url") or raw.get("id") or "").strip()
        if not title or not url.startswith(("http://", "https://")):
            continue
        content = str(raw.get("content_html") or raw.get("content_text") or raw.get("content") or "")
        summary = str(raw.get("summary") or raw.get("description") or raw.get("digest") or "")
        items.append(
            ArticleItem(
                account_name=str(raw.get("account_name") or account_name),
                title=title,
                url=url,
                published_at=parse_datetime(raw.get("date_published") or raw.get("published_at") or raw.get("pubDate") or raw.get("date_modified")),
                author=str(raw.get("author") or raw.get("author_name") or ""),
                summary=strip_html(summary),
                content=content,
                cover_url=str(raw.get("image") or raw.get("cover") or raw.get("picture") or ""),
                source_url=str(raw.get("source_url") or ""),
                source_type=source_type,
                raw=raw,
            )
        )
    return items


def parse_feed(account_name: str, text: str, content_type: str = "", source_type: str = "feed") -> list[ArticleItem]:
    stripped = text.lstrip()
    if "json" in content_type or stripped.startswith(("{", "[")):
        return parse_json_feed(account_name, text, source_type)
    return parse_rss_or_atom(account_name, text, source_type)


def sync_sources(
    sources: list[FeedSource],
    database_url: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    dry_run: bool = False,
) -> dict[str, int]:
    store = ArchiveStore(database_url)
    stats = {"sources": 0, "seen": 0, "inserted": 0, "updated": 0, "failed": 0}
    for source in sources:
        stats["sources"] += 1
        try:
            text, content_type = fetch_feed(source.feed_url, timeout=timeout)
            items = parse_feed(source.account_name, text, content_type, source.source_type)
            stats["seen"] += len(items)
            if dry_run:
                continue
            store.upsert_source(source)
            for item in items:
                inserted = store.upsert_article(item)
                stats["inserted" if inserted else "updated"] += 1
        except Exception as exc:
            stats["failed"] += 1
            print(f"[wechat-archive] failed {source.account_name}: {exc}", file=sys.stderr)
    return stats


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Archive WeChat Official Account feed items.")
    parser.add_argument(
        "--feeds",
        help=(
            "Feed config. Either a JSON file/path, JSON array, or comma-separated "
            "'account_name|feed_url' items. Defaults to WECHAT_ARCHIVE_FEEDS."
        ),
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("WECHAT_ARCHIVE_DATABASE_URL") or f"sqlite:///{DEFAULT_SQLITE_PATH}",
        help="sqlite:///path/to.db or postgresql://user:pass@host:5432/db",
    )
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--dry-run", action="store_true", help="Fetch and parse feeds without writing records.")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    sources = load_sources(args.feeds)
    if not sources:
        parser.error("No feed sources configured. Use --feeds or WECHAT_ARCHIVE_FEEDS.")
    stats = sync_sources(sources, database_url=args.database_url, timeout=args.timeout, dry_run=args.dry_run)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
