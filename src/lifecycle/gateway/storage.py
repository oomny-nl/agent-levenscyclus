"""SQLite-opslag van de poort: eenmalige `jti`'s (overleven een herstart) en notities."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS jtis (
    sub TEXT NOT NULL, jti TEXT NOT NULL, expires INTEGER NOT NULL, PRIMARY KEY (sub, jti)
);
CREATE TABLE IF NOT EXISTS notes (
    number INTEGER PRIMARY KEY, case_id TEXT NOT NULL, text TEXT NOT NULL,
    agent TEXT NOT NULL, agent_name TEXT NOT NULL, owner_name TEXT, timestamp TEXT NOT NULL
);
"""


class GatewayStorage:
    """Eén verbinding; de poort draait als één proces.

    Args:
        pad: Databasebestand.
    """

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def reserve_jti(self, sub: str, jti: str, expires: int) -> bool:
        """Reserveer `(sub, jti)` atomair; False als die al bestaat (hergebruik).

        Verlopen reserveringen worden bij elke aanroep opgeruimd.
        """
        self._db.execute("DELETE FROM jtis WHERE expires < ?", (int(time.time()),))
        try:
            self._db.execute(
                "INSERT INTO jtis (sub, jti, expires) VALUES (?, ?, ?)", (sub, jti, expires)
            )
        except sqlite3.IntegrityError:
            return False
        return True

    def add_note_to(self, case_id: str, text: str, agent: dict[str, Any], timestamp: str) -> int:
        """Sla een conceptnotitie op namens een agent; geeft het nummer."""
        cursor = self._db.execute(
            "INSERT INTO notes (case_id, text, agent, agent_name, owner_name, timestamp)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (case_id, text, agent["id"], agent["name"], agent.get("owner_name"), timestamp),
        )
        return int(cursor.lastrowid or 0)

    def notes(self, case_id: str) -> list[dict[str, Any]]:
        """Notities van een dossier, op volgorde."""
        rows = self._db.execute(
            "SELECT * FROM notes WHERE case_id = ? ORDER BY number", (case_id,)
        ).fetchall()
        return [dict(r) for r in rows]
