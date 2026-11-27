"""Bot state in SQLite (single owner): Telegram offset, owner id, agent session, monitor schedule, spend."""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS spend (day TEXT PRIMARY KEY, usd REAL NOT NULL DEFAULT 0);
"""


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    # generic key/value
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self._db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def put(self, key: str, value: str | None) -> None:
        if value is None:
            self._db.execute("DELETE FROM kv WHERE key = ?", (key,))
            return
        self._db.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # typed accessors
    @property
    def owner_id(self) -> int | None:
        value = self.get("owner_id")
        return int(value) if value else None

    @owner_id.setter
    def owner_id(self, uid: int) -> None:
        self.put("owner_id", str(uid))

    @property
    def session_id(self) -> str | None:
        return self.get("session_id")

    @session_id.setter
    def session_id(self, value: str | None) -> None:
        self.put("session_id", value)

    @property
    def monitor(self) -> dict[str, Any]:
        return json.loads(self.get("monitor", "{}") or "{}")

    @monitor.setter
    def monitor(self, value: dict[str, Any]) -> None:
        self.put("monitor", json.dumps(value, ensure_ascii=False))

    # spend (informational; it is the owner's own API key)
    def add_spend(self, usd: float) -> None:
        self._db.execute(
            "INSERT INTO spend (day, usd) VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET usd = usd + excluded.usd",
            (date.today().isoformat(), usd),
        )

    def spent_today(self) -> float:
        row = self._db.execute("SELECT usd FROM spend WHERE day = ?", (date.today().isoformat(),)).fetchone()
        return float(row["usd"]) if row else 0.0

    def spent_total(self) -> float:
        return float(self._db.execute("SELECT COALESCE(SUM(usd), 0) AS s FROM spend").fetchone()["s"])
