import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from backend.core.config import DB_PATH, KNOWLEDGE_BASE_DIR
from backend.core.extractor import ExtractedArticle, normalize_article_url


def compute_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sanitize_filename(title: str, max_len: int = 60) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", title).strip(" ._")
    return (cleaned[:max_len] or "untitled").strip(" ._")


class ArticleStorage:
    """管理 SQLite 去重索引與 Markdown 知識庫檔案寫入。"""

    def __init__(self, db_path: Path = DB_PATH, kb_dir: Path = KNOWLEDGE_BASE_DIR) -> None:
        self.db_path = db_path
        self.kb_dir = kb_dir
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS articles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url TEXT UNIQUE NOT NULL,
                    content_hash TEXT NOT NULL,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    published_at TEXT NOT NULL DEFAULT '',
                    fetched_at TEXT NOT NULL
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(articles)").fetchall()
            }
            if "published_at" not in cols:
                conn.execute(
                    "ALTER TABLE articles ADD COLUMN published_at TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_articles_content_hash ON articles(content_hash)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS skipped_urls (
                    url TEXT UNIQUE NOT NULL,
                    reason TEXT NOT NULL,
                    checked_at TEXT NOT NULL
                )
                """
            )

    def url_exists(self, url: str) -> bool:
        norm_url = normalize_article_url(url)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM articles WHERE url = ? OR url = ?", (url, norm_url)
            ).fetchone()
            return row is not None

    def record_skipped(self, url: str, reason: str) -> None:
        norm_url = normalize_article_url(url)
        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO skipped_urls (url, reason, checked_at)
                VALUES (?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET reason = excluded.reason, checked_at = excluded.checked_at
                """,
                (norm_url, reason, now_iso),
            )

    def clear_skipped(self, url: str) -> None:
        norm_url = normalize_article_url(url)
        with self._connect() as conn:
            conn.execute("DELETE FROM skipped_urls WHERE url = ? OR url = ?", (url, norm_url))

    def list_skipped_urls(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT url, reason, checked_at FROM skipped_urls ORDER BY checked_at DESC"
            ).fetchall()
            return [dict(row) for row in rows]

    def content_hash_exists(self, content_hash: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM articles WHERE content_hash = ?", (content_hash,)
            ).fetchone()
            return row is not None

    def save_article(self, article: ExtractedArticle) -> Path | None:
        norm_url = normalize_article_url(article.url)
        content_hash = compute_sha256(article.markdown_body)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT url, content_hash, file_path FROM articles WHERE url = ? OR url = ?",
                (article.url, norm_url),
            ).fetchone()

        if existing is not None:
            if existing["content_hash"] == content_hash:
                return None
        elif self.content_hash_exists(content_hash):
            return None

        url_hash6 = compute_sha256(article.url)[:6]
        date_prefix = article.published_at[:10]
        safe_title = sanitize_filename(article.title)
        target_dir = self.kb_dir / article.source
        target_dir.mkdir(parents=True, exist_ok=True)
        file_path = target_dir / f"{date_prefix}_{safe_title}_{url_hash6}.md"

        frontmatter = (
            "---\n"
            f'title: "{article.title.replace(chr(34), chr(39))}"\n'
            f'url: "{article.url}"\n'
            f'source: "{article.source}"\n'
            f'author: "{article.author}"\n'
            f'published_at: "{article.published_at}"\n'
            f'fetched_at: "{article.fetched_at}"\n'
            f'content_hash: "{content_hash}"\n'
            "---\n\n"
        )
        file_path.write_text(frontmatter + article.markdown_body + "\n", encoding="utf-8")

        if existing is not None:
            old_path = Path(existing["file_path"])
            if old_path != file_path and old_path.exists():
                old_path.unlink()
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE articles
                    SET content_hash = ?, source = ?, title = ?, file_path = ?, published_at = ?, fetched_at = ?
                    WHERE url = ?
                    """,
                    (
                        content_hash,
                        article.source,
                        article.title,
                        str(file_path),
                        article.published_at,
                        article.fetched_at,
                        existing["url"],
                    ),
                )
        else:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO articles (url, content_hash, source, title, file_path, published_at, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        article.url,
                        content_hash,
                        article.source,
                        article.title,
                        str(file_path),
                        article.published_at,
                        article.fetched_at,
                    ),
                )
        self.clear_skipped(article.url)
        return file_path

    def list_articles(self, limit: int | None = None) -> list[dict]:
        with self._connect() as conn:
            sql = "SELECT id, url, source, title, file_path, published_at, fetched_at FROM articles ORDER BY id DESC"
            if limit is not None:
                rows = conn.execute(sql + " LIMIT ?", (limit,)).fetchall()
            else:
                rows = conn.execute(sql).fetchall()
            items = []
            for row in rows:
                d = dict(row)
                if not d.get("published_at"):
                    p = Path(d["file_path"])
                    if p.exists():
                        m = re.search(r'^published_at:\s*"([^"]+)"', p.read_text(encoding="utf-8")[:500], re.M)
                        if m:
                            d["published_at"] = m.group(1)
                if not d.get("published_at"):
                    d["published_at"] = (d.get("fetched_at") or "")[:10]
                items.append(d)
            return items

    def get_article(self, article_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, url, source, title, file_path, fetched_at FROM articles WHERE id = ?",
                (article_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def delete_articles(self, article_ids: list[int]) -> int:
        if not article_ids:
            return 0
        placeholders = ",".join("?" for _ in article_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id, file_path FROM articles WHERE id IN ({placeholders})",
                article_ids,
            ).fetchall()
            for row in rows:
                p = Path(row["file_path"])
                if p.exists():
                    p.unlink()
            cur = conn.execute(
                f"DELETE FROM articles WHERE id IN ({placeholders})",
                article_ids,
            )
            return cur.rowcount

    def update_published_at(self, article_id: int, published_at: str) -> None:
        item = self.get_article(article_id)
        if item is None:
            return
        new_path_str = item["file_path"]
        p = Path(item["file_path"])
        if p.exists():
            text = p.read_text(encoding="utf-8")
            updated = re.sub(
                r'^(published_at:\s*")[^"]*(")',
                rf'\g<1>{published_at}\g<2>',
                text,
                count=1,
                flags=re.M,
            )
            if updated != text:
                p.write_text(updated, encoding="utf-8")
            date_prefix = published_at[:10]
            if re.match(r"^\d{4}-\d{2}-\d{2}_", p.name) and not p.name.startswith(f"{date_prefix}_"):
                target = p.with_name(re.sub(r"^\d{4}-\d{2}-\d{2}_", f"{date_prefix}_", p.name, count=1))
                if not target.exists():
                    p.rename(target)
                    new_path_str = str(target)
        with self._connect() as conn:
            conn.execute(
                "UPDATE articles SET published_at = ?, file_path = ? WHERE id = ?",
                (published_at, new_path_str, article_id),
            )

    def sync_local_markdown_files(self) -> dict[str, int]:
        """掃描 knowledge_base/ 內所有 .md 檔，將尚未登記至 SQLite 的檔案補寫入索引。"""
        if not self.kb_dir.exists():
            return {"imported": 0, "skipped": 0, "errors": 0}

        imported = 0
        skipped = 0
        errors = 0
        for md_path in sorted(self.kb_dir.rglob("*.md")):
            try:
                text = md_path.read_text(encoding="utf-8")
                m_fm = re.match(r"^---\r?\n([\s\S]*?)\r?\n---\r?\n*([\s\S]*)$", text)
                if not m_fm:
                    skipped += 1
                    continue
                fm_text, body = m_fm.group(1), m_fm.group(2).strip()
                meta: dict[str, str] = {}
                for line in fm_text.splitlines():
                    kv = re.match(r'^([a-zA-Z_]+):\s*"?(.*?)"?\s*$', line.strip())
                    if kv:
                        meta[kv.group(1)] = kv.group(2)

                url = meta.get("url", "").strip()
                if not url:
                    skipped += 1
                    continue
                if self.url_exists(url):
                    skipped += 1
                    continue

                source = meta.get("source") or md_path.parent.name
                title = meta.get("title") or md_path.stem
                published_at = meta.get("published_at") or md_path.name[:10]
                fetched_at = meta.get("fetched_at") or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
                content_hash = meta.get("content_hash") or compute_sha256(body)

                with self._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO articles (url, content_hash, source, title, file_path, published_at, fetched_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (url, content_hash, source, title, str(md_path), published_at, fetched_at),
                    )
                self.clear_skipped(url)
                imported += 1
            except Exception:
                errors += 1

        return {"imported": imported, "skipped": skipped, "errors": errors}
