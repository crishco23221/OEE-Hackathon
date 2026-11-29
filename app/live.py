"""Приём событий станка в реальном времени (эмулятор ТПА или шлюз цеха) и рассылка подписчикам.

Формат события (JSON):
  {"type": "shift_start", "machine_id", "shift_id", "time", "shift": {...поля shifts.csv...},
                          "breaks": [{"start","end"}]}
  {"type": "state",       "machine_id", "shift_id", "time", "record_id", "state"}   # смена состояния
  {"type": "cycle",       "machine_id", "shift_id", "time", "cycle_no", "duration_s", "produced"}
  {"type": "message",     "machine_id", "shift_id", "time", "record_id", "message"}
  {"type": "note",        "machine_id", "shift_id", "time", "record_id", "start", "end", "comment"}
  {"type": "quality",     "machine_id", "shift_id", "time", "scope", "produced", "rejected"}
  {"type": "shift_end",   "machine_id", "shift_id", "time"}

Событие state закрывает предыдущее открытое состояние станка в момент `time` и открывает новое.
Когда закрывается STOP или приходит заметка, остановка сразу анализируется ИИ.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any

from .analysis import analyze_shift


class Broker:
    """Простая in-process шина: каждому SSE-подписчику — своя очередь."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, payload: dict) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass


broker = Broker()

REQUIRED = {
    "shift_start": ["shift"], "state": ["record_id", "state"],
    "cycle": ["cycle_no", "duration_s", "produced"], "message": ["record_id", "message"],
    "note": ["record_id", "start", "end", "comment"], "quality": ["scope", "produced", "rejected"],
    "shift_end": [],
}


def _close_open_state(conn: sqlite3.Connection, ev: dict) -> str | None:
    row = conn.execute("SELECT record_id, state FROM states WHERE machine_id=? AND shift_id=? AND end IS NULL",
                       (ev["machine_id"], ev["shift_id"])).fetchone()
    if row:
        conn.execute("UPDATE states SET end=? WHERE record_id=?", (ev["time"], row["record_id"]))
        return row["state"]
    return None


def ingest(conn: sqlite3.Connection, ev: dict[str, Any]) -> dict:
    etype = ev.get("type")
    if etype not in REQUIRED:
        raise ValueError(f"неизвестный тип события: {etype}")
    missing = [k for k in ["machine_id", "shift_id", "time", *REQUIRED[etype]] if k not in ev]
    if missing:
        raise ValueError(f"нет полей: {', '.join(missing)}")
    m, s, t = ev["machine_id"], ev["shift_id"], ev["time"]
    analyze = False

    with conn:
        if etype == "shift_start":
            sh = ev["shift"]
            # повторный запуск эмулятора: начинаем смену заново
            conn.execute("DELETE FROM shifts WHERE shift_id=?", (s,))
            conn.execute(
                """INSERT INTO shifts (shift_id, machine_id, product, start, end, planned_seconds,
                       ideal_cycle_s, active_cavities, target_good, source)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'live')""",
                (s, m, sh["product"], sh["start"], sh["end"], int(sh["planned_seconds"]),
                 float(sh["ideal_cycle_s"]), int(sh["active_cavities"]), int(sh["target_good"])))
            for b in ev.get("breaks", []):
                conn.execute("INSERT INTO planned_breaks (machine_id, shift_id, start, end) VALUES (?,?,?,?)",
                             (m, s, b["start"], b["end"]))
        elif etype == "state":
            closed = _close_open_state(conn, ev)
            analyze = closed == "STOP"
            conn.execute("INSERT INTO states (record_id, machine_id, shift_id, start, end, state) "
                         "VALUES (?, ?, ?, ?, NULL, ?)", (ev["record_id"], m, s, t, ev["state"]))
        elif etype == "cycle":
            conn.execute("INSERT OR REPLACE INTO cycles (machine_id, shift_id, cycle_no, end, duration_s, produced) "
                         "VALUES (?, ?, ?, ?, ?, ?)",
                         (m, s, int(ev["cycle_no"]), t, float(ev["duration_s"]), int(ev["produced"])))
        elif etype == "message":
            conn.execute("INSERT OR REPLACE INTO messages (record_id, machine_id, shift_id, time, message) "
                         "VALUES (?, ?, ?, ?, ?)", (ev["record_id"], m, s, t, ev["message"]))
        elif etype == "note":
            conn.execute("INSERT OR REPLACE INTO notes (record_id, machine_id, shift_id, start, end, comment) "
                         "VALUES (?, ?, ?, ?, ?, ?)", (ev["record_id"], m, s, ev["start"], ev["end"], ev["comment"]))
            analyze = True
        elif etype == "quality":
            conn.execute("INSERT OR REPLACE INTO quality (shift_id, machine_id, scope, produced, rejected) "
                         "VALUES (?, ?, ?, ?, ?)", (s, m, ev["scope"], int(ev["produced"]), int(ev["rejected"])))
        elif etype == "shift_end":
            analyze = _close_open_state(conn, ev) == "STOP"

    if analyze:
        analyze_shift(conn, s)
    broker.publish({"event": ev})
    return {"ok": True, "analyzed": analyze}


def sse_format(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
