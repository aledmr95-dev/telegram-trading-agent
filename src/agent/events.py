"""Registro eventi: SQLite, solo aggiunte, con catena di hash per rilevare manomissioni.

Ogni segnale, decisione del rischio, ordine, fill, cambio di allerta e comando Telegram
diventa un evento. Metriche e report si ricalcolano da qui.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

GENESIS = "0" * 64

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT    NOT NULL,
    type      TEXT    NOT NULL,
    payload   TEXT    NOT NULL,
    prev_hash TEXT    NOT NULL,
    hash      TEXT    NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS events_type ON events(type);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'registro eventi: modifiche vietate'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'registro eventi: cancellazioni vietate'); END;
"""


def _default(obj):
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"tipo non serializzabile: {type(obj).__name__}")


def _canonical(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=_default)


def _hash(prev_hash: str, ts: str, type_: str, payload_json: str) -> str:
    return hashlib.sha256(f"{prev_hash}|{ts}|{type_}|{payload_json}".encode()).hexdigest()


@dataclass(frozen=True)
class Event:
    seq: int
    ts: str
    type: str
    payload: dict


class EventStore:
    def __init__(self, path: str | Path, durable: bool = True):
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        if not durable:  # solo per il backtest: si puo rifare, conta la velocita
            self._db.execute("PRAGMA synchronous=OFF")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def _last_hash(self) -> str:
        row = self._db.execute("SELECT hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        return row[0] if row else GENESIS

    def append(self, type_: str, payload: dict, ts: datetime | None = None) -> int:
        stamp = (ts or datetime.now(UTC)).isoformat()
        body = _canonical(payload)
        self._db.execute("BEGIN IMMEDIATE")
        try:
            prev = self._last_hash()
            digest = _hash(prev, stamp, type_, body)
            cur = self._db.execute(
                "INSERT INTO events (ts, type, payload, prev_hash, hash) VALUES (?, ?, ?, ?, ?)",
                (stamp, type_, body, prev, digest),
            )
            self._db.execute("COMMIT")
        except Exception:
            self._db.execute("ROLLBACK")
            raise
        return int(cur.lastrowid)

    def iter(self, type_: str | None = None, after_seq: int = 0) -> Iterator[Event]:
        sql = "SELECT seq, ts, type, payload FROM events WHERE seq > ?"
        args: list = [after_seq]
        if type_ is not None:
            sql += " AND type = ?"
            args.append(type_)
        for seq, ts, t, body in self._db.execute(sql + " ORDER BY seq", args):
            yield Event(seq=seq, ts=ts, type=t, payload=json.loads(body))

    def verify(self) -> tuple[bool, int | None]:
        """Ricontrolla la catena. Ritorna (valida, primo seq rotto)."""
        prev = GENESIS
        rows = self._db.execute("SELECT seq, ts, type, payload, prev_hash, hash FROM events ORDER BY seq")
        for seq, ts, t, body, prev_hash, digest in rows:
            if prev_hash != prev or _hash(prev, ts, t, body) != digest:
                return False, seq
            prev = digest
        return True, None
