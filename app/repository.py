"""Чтение данных одной смены из базы."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field


@dataclass
class ShiftData:
    shift: dict
    states: list[dict] = field(default_factory=list)
    messages: list[dict] = field(default_factory=list)
    notes: list[dict] = field(default_factory=list)
    breaks: list[dict] = field(default_factory=list)
    cycles: list[dict] = field(default_factory=list)
    quality: dict | None = None
    analysis: dict[str, dict] = field(default_factory=dict)    # stop_record_id -> анализ ИИ
    decisions: dict[str, dict] = field(default_factory=dict)   # stop_record_id -> последнее решение


def _rows(conn: sqlite3.Connection, sql: str, *args) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def list_shifts(conn: sqlite3.Connection) -> list[dict]:
    return _rows(conn, "SELECT shift_id, machine_id, product, start, end, source FROM shifts "
                       "ORDER BY start, machine_id")


def load_shift(conn: sqlite3.Connection, shift_id: str) -> ShiftData | None:
    shift = conn.execute("SELECT * FROM shifts WHERE shift_id = ?", (shift_id,)).fetchone()
    if shift is None:
        return None
    shift = dict(shift)
    key = (shift["machine_id"], shift_id)
    data = ShiftData(
        shift=shift,
        states=_rows(conn, "SELECT * FROM states WHERE machine_id=? AND shift_id=? ORDER BY start", *key),
        messages=_rows(conn, "SELECT * FROM messages WHERE machine_id=? AND shift_id=? ORDER BY time", *key),
        notes=_rows(conn, "SELECT * FROM notes WHERE machine_id=? AND shift_id=? ORDER BY start", *key),
        breaks=_rows(conn, "SELECT * FROM planned_breaks WHERE machine_id=? AND shift_id=? ORDER BY start", *key),
        cycles=_rows(conn, "SELECT cycle_no, end, duration_s, produced FROM cycles "
                           "WHERE machine_id=? AND shift_id=? ORDER BY cycle_no", *key),
    )
    q = conn.execute("SELECT * FROM quality WHERE shift_id = ?", (shift_id,)).fetchone()
    data.quality = dict(q) if q else None
    data.analysis = {r["stop_record_id"]: r for r in
                     _rows(conn, "SELECT * FROM stop_analysis WHERE shift_id = ?", shift_id)}
    for r in _rows(conn, """SELECT d.* FROM stop_decisions d
                            JOIN (SELECT stop_record_id, MAX(id) AS id FROM stop_decisions
                                  WHERE shift_id = ? GROUP BY stop_record_id) last ON last.id = d.id""",
                   shift_id):
        data.decisions[r["stop_record_id"]] = r
    return data
