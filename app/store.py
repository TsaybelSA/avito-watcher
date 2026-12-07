from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id            TEXT PRIMARY KEY,
  query_name    TEXT,
  title         TEXT,
  price         INTEGER,
  price_full    TEXT,
  url           TEXT,
  location      TEXT,
  published_at  TEXT,
  photo_url     TEXT,
  first_seen_at TEXT NOT NULL,
  last_seen_at  TEXT NOT NULL,
  notified_at   TEXT
);

CREATE TABLE IF NOT EXISTS price_history (
  item_id TEXT NOT NULL,
  price   INTEGER,
  seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_price_history_item
  ON price_history(item_id, seen_at);

CREATE TABLE IF NOT EXISTS queries_state (
  name          TEXT PRIMARY KEY,
  last_run_at   TEXT,
  last_ok_at    TEXT,
  last_error    TEXT,
  baseline_done INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS searches (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  name          TEXT NOT NULL UNIQUE,
  url           TEXT NOT NULL,
  enabled       INTEGER NOT NULL DEFAULT 1,
  interval_min  INTEGER NOT NULL DEFAULT 5,
  exclude_words TEXT NOT NULL DEFAULT '',
  min_price     INTEGER,
  max_price     INTEGER,
  require_photo INTEGER NOT NULL DEFAULT 0,
  created_at    TEXT NOT NULL
);
"""

SEARCH_FIELDS = {
    "name",
    "url",
    "enabled",
    "interval_min",
    "exclude_words",
    "min_price",
    "max_price",
    "require_photo",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: Path, retention_days: int = 30):
        self.retention_days = retention_days
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def count_searches(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM searches").fetchone()[0])

    def list_searches(self, enabled_only: bool = False) -> list[sqlite3.Row]:
        query = "SELECT * FROM searches"
        if enabled_only:
            query += " WHERE enabled = 1"
        query += " ORDER BY id"
        return self.conn.execute(query).fetchall()

    def get_search(self, search_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM searches WHERE id = ?", (search_id,)
        ).fetchone()

    def get_search_by_name(self, name: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM searches WHERE name = ?", (name,)
        ).fetchone()

    def add_search(
        self,
        name: str,
        url: str,
        interval_min: int = 5,
        enabled: bool = True,
        exclude_words: str = "",
        min_price: int | None = None,
        max_price: int | None = None,
        require_photo: bool = False,
    ) -> int:
        cursor = self.conn.execute(
            """INSERT INTO searches (name, url, enabled, interval_min, exclude_words,
               min_price, max_price, require_photo, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                url,
                int(enabled),
                int(interval_min),
                exclude_words or "",
                min_price,
                max_price,
                int(require_photo),
                utcnow(),
            ),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def update_search(self, search_id: int, **fields) -> None:
        allowed = {key: value for key, value in fields.items() if key in SEARCH_FIELDS}
        if not allowed:
            return
        assignments = ", ".join(f"{key} = ?" for key in allowed)
        self.conn.execute(
            f"UPDATE searches SET {assignments} WHERE id = ?",
            [*allowed.values(), search_id],
        )
        self.conn.commit()

    def rename_search(self, search_id: int, new_name: str) -> bool:
        row = self.get_search(search_id)
        if row is None:
            return False
        old_name = row["name"]
        try:
            self.conn.execute(
                "UPDATE searches SET name = ? WHERE id = ?", (new_name, search_id)
            )
            self.conn.execute(
                "UPDATE queries_state SET name = ? WHERE name = ?",
                (new_name, old_name),
            )
            self.conn.commit()
        except sqlite3.IntegrityError:
            self.conn.rollback()
            return False
        return True

    def delete_search(self, search_id: int) -> dict | None:
        row = self.get_search(search_id)
        if row is None:
            return None
        self.conn.execute("DELETE FROM searches WHERE id = ?", (search_id,))
        self.conn.execute("DELETE FROM queries_state WHERE name = ?", (row["name"],))
        self.conn.commit()
        return dict(row)

    def reset_query_state(self, name: str) -> None:
        self.conn.execute(
            """UPDATE queries_state SET baseline_done = 0, last_run_at = NULL,
               last_ok_at = NULL, last_error = NULL WHERE name = ?""",
            (name,),
        )
        self.conn.commit()

    def query_state(self, name: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM queries_state WHERE name = ?", (name,)
        ).fetchone()

    def set_query_state(self, name: str, **fields) -> None:
        if not fields:
            return
        self.conn.execute(
            "INSERT INTO queries_state(name) VALUES (?) ON CONFLICT(name) DO NOTHING",
            (name,),
        )
        assignments = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values()) + [name]
        self.conn.execute(
            f"UPDATE queries_state SET {assignments} WHERE name = ?", values
        )
        self.conn.commit()

    def baseline_done(self, name: str) -> bool:
        row = self.query_state(name)
        return bool(row and row["baseline_done"])

    def mark_baseline(self, name: str) -> None:
        self.set_query_state(name, baseline_done=1)

    def process(
        self, query_name: str, items: list[dict], baseline: bool = False
    ) -> tuple[list[dict], list[dict]]:
        now = utcnow()
        new_items: list[dict] = []
        price_drops: list[dict] = []
        for item in items:
            row = self.conn.execute(
                "SELECT price, notified_at FROM items WHERE id = ?", (item["id"],)
            ).fetchone()
            if row is None:
                self.conn.execute(
                    """INSERT INTO items (id, query_name, title, price, price_full, url,
                       location, published_at, photo_url, first_seen_at, last_seen_at, notified_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item["id"],
                        query_name,
                        item.get("title"),
                        item.get("price"),
                        item.get("price_full"),
                        item.get("url"),
                        item.get("location"),
                        item.get("published_at"),
                        item.get("photo_url"),
                        now,
                        now,
                        now if baseline else None,
                    ),
                )
                self.conn.execute(
                    "INSERT INTO price_history (item_id, price, seen_at) VALUES (?, ?, ?)",
                    (item["id"], item.get("price"), now),
                )
                if not baseline:
                    new_items.append(item)
                continue

            self.conn.execute(
                """UPDATE items SET last_seen_at = ?, title = ?, price = ?, price_full = ?,
                   url = ?, location = ?, published_at = ?, photo_url = ? WHERE id = ?""",
                (
                    now,
                    item.get("title"),
                    item.get("price"),
                    item.get("price_full"),
                    item.get("url"),
                    item.get("location"),
                    item.get("published_at"),
                    item.get("photo_url"),
                    item["id"],
                ),
            )
            old_price = row["price"]
            new_price = item.get("price")
            if new_price is not None and old_price != new_price:
                self.conn.execute(
                    "INSERT INTO price_history (item_id, price, seen_at) VALUES (?, ?, ?)",
                    (item["id"], new_price, now),
                )
                if (
                    not baseline
                    and old_price is not None
                    and new_price < old_price
                    and row["notified_at"] is not None
                ):
                    price_drops.append({**item, "old_price": old_price})
        self.conn.commit()
        return new_items, price_drops

    def mark_notified(self, item_ids: list[str]) -> None:
        if not item_ids:
            return
        now = utcnow()
        self.conn.executemany(
            "UPDATE items SET notified_at = ? WHERE id = ?",
            [(now, item_id) for item_id in item_ids],
        )
        self.conn.commit()

    def pending_notifications(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT * FROM items
               WHERE notified_at IS NULL AND first_seen_at <= ?
               ORDER BY first_seen_at LIMIT ?""",
            (utcnow(), limit),
        ).fetchall()

    def cleanup(self) -> None:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        ).isoformat(timespec="seconds")
        self.conn.execute("DELETE FROM price_history WHERE seen_at < ?", (cutoff,))
        self.conn.commit()

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            """INSERT INTO meta(key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, value),
        )
        self.conn.commit()
