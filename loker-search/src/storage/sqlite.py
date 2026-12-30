"""SQLite storage — also the cross-run duplicate store.

Schema is derived from :data:`src.models.job_post.OUTPUT_FIELDS`, so adding a
field to the model adds the column; a startup migration adds any column that is
missing from an existing database rather than failing.

``dedup_keys`` is a separate table holding every key a stored record answered
to (``id:``, ``url:``, ``hash:``). That is what makes ``dedup.cross_run`` work:
a record re-encountered next week matches on whichever key is available, not
just the one that happened to win last time.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Optional

from ..models.job_post import OUTPUT_FIELDS, JobPost
from ..utils.dedup import canonical_post_url, content_hash

log = logging.getLogger(__name__)

# Columns that get a real type; everything else is TEXT.
_COLUMN_TYPES = {
    "is_job_post": "INTEGER",
    "job_confidence": "REAL",
    "location_confidence": "REAL",
    "like_count": "INTEGER",
    "comment_count": "INTEGER",
}


def _column_type(name: str) -> str:
    return _COLUMN_TYPES.get(name, "TEXT")


class SQLiteStore:
    """Row store + cross-run dedup index."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()
        self._migrate()

    # -- schema --------------------------------------------------------------
    def _init_schema(self) -> None:
        columns = ",\n    ".join(
            f"{name} {_column_type(name)}" for name in OUTPUT_FIELDS if name != "post_id"
        )
        self.conn.executescript(
            f"""
            PRAGMA journal_mode=WAL;

            CREATE TABLE IF NOT EXISTS job_posts (
                post_id TEXT PRIMARY KEY,
                {columns},
                first_seen_at TEXT,
                last_seen_at  TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_province    ON job_posts(province);
            CREATE INDEX IF NOT EXISTS idx_jobs_published    ON job_posts(published_at);
            CREATE INDEX IF NOT EXISTS idx_jobs_account      ON job_posts(account_username);
            CREATE INDEX IF NOT EXISTS idx_jobs_is_job       ON job_posts(is_job_post);
            CREATE INDEX IF NOT EXISTS idx_jobs_prov_pub     ON job_posts(province, published_at);

            CREATE TABLE IF NOT EXISTS dedup_keys (
                key       TEXT PRIMARY KEY,
                post_id   TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS runs (
                run_id      TEXT PRIMARY KEY,
                started_at  TEXT,
                finished_at TEXT,
                provinces   TEXT,
                start_date  TEXT,
                end_date    TEXT,
                stats_json  TEXT
            );
            """
        )
        self.conn.commit()

    def _migrate(self) -> None:
        """Add any model field missing from an older database file."""
        existing = {row["name"] for row in self.conn.execute("PRAGMA table_info(job_posts)")}
        for name in OUTPUT_FIELDS:
            if name not in existing:
                log.info("sqlite: adding new column job_posts.%s", name)
                self.conn.execute(f"ALTER TABLE job_posts ADD COLUMN {name} {_column_type(name)}")
        self.conn.commit()

    # -- dedup interface (src.utils.dedup.SeenStore) -------------------------
    def has_key(self, key: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM dedup_keys WHERE key = ? LIMIT 1", (key,)).fetchone()
        return row is not None

    def _record_keys(self, record: dict[str, Any]) -> None:
        """Index every key this record could later be recognised by."""
        post_id = record.get("post_id")
        keys = []
        if post_id:
            keys.append(f"id:{post_id}")
        url = canonical_post_url(record.get("post_url"))
        if url:
            keys.append(f"url:{url}")
        keys.append("hash:" + content_hash(
            record.get("account_username"), record.get("published_at"), record.get("caption")
        ))
        self.conn.executemany(
            "INSERT OR IGNORE INTO dedup_keys(key, post_id) VALUES (?, ?)",
            [(k, post_id) for k in keys],
        )

    # -- writes --------------------------------------------------------------
    def upsert(self, post: JobPost) -> None:
        self.upsert_many([post])

    def upsert_many(self, posts: Iterable[JobPost]) -> int:
        rows = [p.to_row() for p in posts]
        if not rows:
            return 0

        columns = [c for c in OUTPUT_FIELDS]
        placeholders = ", ".join("?" for _ in columns)
        updatable = [c for c in columns if c != "post_id"]
        update_clause = ", ".join(f"{c}=excluded.{c}" for c in updatable)

        sql = (
            f"INSERT INTO job_posts ({', '.join(columns)}, first_seen_at, last_seen_at) "
            f"VALUES ({placeholders}, COALESCE((SELECT first_seen_at FROM job_posts WHERE post_id = ?), ?), ?) "
            f"ON CONFLICT(post_id) DO UPDATE SET {update_clause}, last_seen_at=excluded.last_seen_at"
        )

        written = 0
        for row in rows:
            if not row.get("post_id"):
                # Without a primary key we cannot upsert; synthesise one from the
                # content hash so the row is still stored and still deduplicated.
                row["post_id"] = "hash:" + content_hash(
                    row.get("account_username"), row.get("published_at"), row.get("caption")
                )
            values = [_coerce(row.get(c)) for c in columns]
            scraped = row.get("scraped_at")
            self.conn.execute(sql, [*values, row["post_id"], scraped, scraped])
            self._record_keys(row)
            written += 1

        self.conn.commit()
        return written

    def record_run(self, run_id: str, meta: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO runs(run_id, started_at, finished_at, provinces, "
            "start_date, end_date, stats_json) VALUES (?,?,?,?,?,?,?)",
            (
                run_id,
                meta.get("started_at"),
                meta.get("finished_at"),
                json.dumps(meta.get("provinces"), ensure_ascii=False),
                meta.get("start_date"),
                meta.get("end_date"),
                json.dumps(meta.get("stats"), ensure_ascii=False),
            ),
        )
        self.conn.commit()

    # -- reads ---------------------------------------------------------------
    def count(self, where: str = "", params: tuple = ()) -> int:
        sql = "SELECT COUNT(*) AS n FROM job_posts"
        if where:
            sql += f" WHERE {where}"
        return int(self.conn.execute(sql, params).fetchone()["n"])

    def by_province(self) -> list[tuple[str, int]]:
        rows = self.conn.execute(
            "SELECT COALESCE(province,'(undetected)') AS p, COUNT(*) AS n "
            "FROM job_posts GROUP BY p ORDER BY n DESC"
        ).fetchall()
        return [(r["p"], r["n"]) for r in rows]

    def sample(self, limit: int = 5, where: str = "is_job_post = 1") -> list[dict]:
        sql = f"SELECT * FROM job_posts WHERE {where} ORDER BY published_at DESC LIMIT ?"
        return [dict(r) for r in self.conn.execute(sql, (limit,)).fetchall()]

    def close(self) -> None:
        try:
            self.conn.commit()
        finally:
            self.conn.close()

    def __enter__(self) -> "SQLiteStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _coerce(value: Any) -> Any:
    """SQLite accepts str/int/float/bytes/None — everything else is JSON."""
    if value is None or isinstance(value, (str, int, float, bytes)):
        return value
    if isinstance(value, bool):
        return int(value)
    return json.dumps(value, ensure_ascii=False)
