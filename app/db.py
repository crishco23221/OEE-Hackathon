"""Схема SQLite и доступ к базе.

Модель данных повторяет выгрузки цеха (shifts / states / messages / notes / quality / cycles)
и добавляет две собственные таблицы:
  * stop_analysis  - вывод ИИ по каждой остановке (пересчитывается, не редактируется руками);
  * stop_decisions - журнал решений мастера (только добавление, последняя запись = действующая).
Все таблицы индексированы по (machine_id, shift_id), поэтому рост числа смен и станков
не замедляет выборку одной смены. Схема переносится на PostgreSQL без изменений логики.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS shifts (
    shift_id        TEXT PRIMARY KEY,
    machine_id      TEXT NOT NULL,
    product         TEXT NOT NULL,
    start           TEXT NOT NULL,
    end             TEXT NOT NULL,
    planned_seconds INTEGER NOT NULL,
    ideal_cycle_s   REAL NOT NULL,
    active_cavities INTEGER NOT NULL,
    target_good     INTEGER NOT NULL,
    source          TEXT NOT NULL DEFAULT 'csv'   -- csv | live
);
CREATE INDEX IF NOT EXISTS ix_shifts_machine ON shifts(machine_id, start);

CREATE TABLE IF NOT EXISTS planned_breaks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id TEXT NOT NULL,
    shift_id   TEXT NOT NULL REFERENCES shifts(shift_id) ON DELETE CASCADE,
    start      TEXT NOT NULL,
    end        TEXT NOT NULL,
    UNIQUE (shift_id, start)
);

CREATE TABLE IF NOT EXISTS states (
    record_id  TEXT PRIMARY KEY,
    machine_id TEXT NOT NULL,
    shift_id   TEXT NOT NULL REFERENCES shifts(shift_id) ON DELETE CASCADE,
    start      TEXT NOT NULL,
    end        TEXT,                -- NULL = состояние ещё длится (живой поток)
    state      TEXT NOT NULL CHECK (state IN ('RUN','STOP','BREAK','NO_SIGNAL'))
);
CREATE INDEX IF NOT EXISTS ix_states_shift ON states(machine_id, shift_id, start);

CREATE TABLE IF NOT EXISTS messages (
    record_id  TEXT PRIMARY KEY,
    machine_id TEXT NOT NULL,
    shift_id   TEXT NOT NULL REFERENCES shifts(shift_id) ON DELETE CASCADE,
    time       TEXT NOT NULL,
    message    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_shift ON messages(machine_id, shift_id, time);

CREATE TABLE IF NOT EXISTS notes (
    record_id  TEXT PRIMARY KEY,
    machine_id TEXT NOT NULL,
    shift_id   TEXT NOT NULL REFERENCES shifts(shift_id) ON DELETE CASCADE,
    start      TEXT NOT NULL,
    end        TEXT NOT NULL,
    comment    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_notes_shift ON notes(machine_id, shift_id, start);

CREATE TABLE IF NOT EXISTS quality (
    shift_id   TEXT PRIMARY KEY REFERENCES shifts(shift_id) ON DELETE CASCADE,
    machine_id TEXT NOT NULL,
    scope      TEXT NOT NULL CHECK (scope IN ('whole_shift','observed_cycles_only')),
    produced   INTEGER NOT NULL,
    rejected   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS cycles (
    machine_id TEXT NOT NULL,
    shift_id   TEXT NOT NULL REFERENCES shifts(shift_id) ON DELETE CASCADE,
    cycle_no   INTEGER NOT NULL,
    end        TEXT NOT NULL,
    duration_s REAL NOT NULL,
    produced   INTEGER NOT NULL,
    PRIMARY KEY (shift_id, cycle_no)
);

CREATE TABLE IF NOT EXISTS stop_analysis (
    stop_record_id      TEXT PRIMARY KEY REFERENCES states(record_id) ON DELETE CASCADE,
    shift_id            TEXT NOT NULL,
    ai_category         TEXT NOT NULL,
    ai_confidence       REAL NOT NULL,
    needs_clarification INTEGER NOT NULL,
    explanation         TEXT NOT NULL,
    details_json        TEXT NOT NULL,
    model_version       TEXT NOT NULL,
    analyzed_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_analysis_shift ON stop_analysis(shift_id);

CREATE TABLE IF NOT EXISTS stop_decisions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    stop_record_id TEXT NOT NULL REFERENCES states(record_id) ON DELETE CASCADE,
    shift_id       TEXT NOT NULL,
    category       TEXT NOT NULL,
    decided_by     TEXT NOT NULL,
    comment        TEXT,
    decided_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_decisions_stop ON stop_decisions(stop_record_id, id);
"""

# Все таблицы: сначала зависимые, потом shifts - в таком порядке их можно очистить (сброс демо).
TABLES = ("stop_decisions", "stop_analysis", "cycles", "quality", "notes", "messages",
          "states", "planned_breaks", "shifts")


def connect(path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or config.DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
