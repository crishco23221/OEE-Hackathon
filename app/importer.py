"""Импорт выгрузок цеха (CSV, UTF-8 с BOM, запятая) в базу.

Импорт идемпотентен: повторная загрузка того же файла обновляет строки по ключу
(record_id / shift_id / cycle_no) и НЕ стирает решения мастера.
"""
from __future__ import annotations

import csv
import io
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .timeutil import parse_ts

# Таблица -> (обязательные колонки, SQL upsert)
TABLES: dict[str, tuple[list[str], str]] = {
    "shifts": (
        ["machine_id", "shift_id", "product", "start", "end", "planned_seconds",
         "ideal_cycle_s", "active_cavities", "target_good"],
        """INSERT INTO shifts (machine_id, shift_id, product, start, end, planned_seconds,
                               ideal_cycle_s, active_cavities, target_good)
           VALUES (:machine_id, :shift_id, :product, :start, :end, :planned_seconds,
                   :ideal_cycle_s, :active_cavities, :target_good)
           ON CONFLICT(shift_id) DO UPDATE SET
               machine_id=excluded.machine_id, product=excluded.product, start=excluded.start,
               end=excluded.end, planned_seconds=excluded.planned_seconds,
               ideal_cycle_s=excluded.ideal_cycle_s, active_cavities=excluded.active_cavities,
               target_good=excluded.target_good""",
    ),
    "planned_breaks": (
        ["machine_id", "shift_id", "start", "end"],
        """INSERT INTO planned_breaks (machine_id, shift_id, start, end)
           VALUES (:machine_id, :shift_id, :start, :end)
           ON CONFLICT(shift_id, start) DO UPDATE SET end=excluded.end""",
    ),
    "states": (
        ["machine_id", "shift_id", "record_id", "start", "end", "state"],
        """INSERT INTO states (machine_id, shift_id, record_id, start, end, state)
           VALUES (:machine_id, :shift_id, :record_id, :start, :end, :state)
           ON CONFLICT(record_id) DO UPDATE SET start=excluded.start, end=excluded.end,
               state=excluded.state""",
    ),
    "messages": (
        ["machine_id", "shift_id", "record_id", "time", "message"],
        """INSERT INTO messages (machine_id, shift_id, record_id, time, message)
           VALUES (:machine_id, :shift_id, :record_id, :time, :message)
           ON CONFLICT(record_id) DO UPDATE SET time=excluded.time, message=excluded.message""",
    ),
    "notes": (
        ["machine_id", "shift_id", "record_id", "start", "end", "comment"],
        """INSERT INTO notes (machine_id, shift_id, record_id, start, end, comment)
           VALUES (:machine_id, :shift_id, :record_id, :start, :end, :comment)
           ON CONFLICT(record_id) DO UPDATE SET start=excluded.start, end=excluded.end,
               comment=excluded.comment""",
    ),
    "quality": (
        ["machine_id", "shift_id", "scope", "produced", "rejected"],
        """INSERT INTO quality (machine_id, shift_id, scope, produced, rejected)
           VALUES (:machine_id, :shift_id, :scope, :produced, :rejected)
           ON CONFLICT(shift_id) DO UPDATE SET scope=excluded.scope,
               produced=excluded.produced, rejected=excluded.rejected""",
    ),
    "cycles": (
        ["machine_id", "shift_id", "cycle_no", "end", "duration_s", "produced"],
        """INSERT INTO cycles (machine_id, shift_id, cycle_no, end, duration_s, produced)
           VALUES (:machine_id, :shift_id, :cycle_no, :end, :duration_s, :produced)
           ON CONFLICT(shift_id, cycle_no) DO UPDATE SET end=excluded.end,
               duration_s=excluded.duration_s, produced=excluded.produced""",
    ),
}
# shifts первыми: на них ссылаются остальные таблицы.
ORDER = ["shifts", "planned_breaks", "states", "messages", "notes", "quality", "cycles"]
TIME_COLUMNS = {"start", "end", "time"}
INT_COLUMNS = {"planned_seconds", "active_cavities", "target_good", "produced", "rejected", "cycle_no"}
FLOAT_COLUMNS = {"ideal_cycle_s", "duration_s"}


@dataclass
class ImportReport:
    rows: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    shift_ids: set[str] = field(default_factory=set)

    @property
    def ok(self) -> bool:
        return not self.errors


def _coerce(table: str, line_no: int, row: dict[str, str], report: ImportReport) -> dict | None:
    out: dict = {}
    for key, raw in row.items():
        if key is None:
            continue
        value = (raw or "").strip()
        try:
            if key in TIME_COLUMNS:
                parse_ts(value)  # проверяем формат, храним исходную ISO-строку
            elif key in INT_COLUMNS:
                value = int(value)
            elif key in FLOAT_COLUMNS:
                value = float(value)
        except ValueError:
            report.errors.append(f"{table}.csv, строка {line_no}: некорректное значение {key}={raw!r}")
            return None
        out[key] = value
    return out


MAX_ERRORS_PER_FILE = 5   # дальше — только счётчик, чтобы отчёт оставался читаемым


def decode_csv(raw: bytes) -> str:
    """Выгрузки бывают в UTF-8 (с BOM или без) и в Windows-1251 — так сохраняет русский Excel."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1251")


def _delimiter(text: str) -> str:
    """Русский Excel сохраняет CSV через точку с запятой; выгрузки системы — через запятую."""
    header = text.lstrip("﻿").split("\n", 1)[0]
    return ";" if header.count(";") > header.count(",") else ","


def import_tables(conn: sqlite3.Connection, sources: dict[str, str]) -> ImportReport:
    """sources: имя таблицы -> содержимое CSV. Отсутствующие таблицы пропускаются."""
    report = ImportReport()
    with conn:
        for table in ORDER:
            if table not in sources:
                continue
            required, sql = TABLES[table]
            text = sources[table].lstrip("﻿")
            reader = csv.DictReader(io.StringIO(text), delimiter=_delimiter(text))
            reader.fieldnames = [(f or "").strip() for f in (reader.fieldnames or [])]
            missing = [c for c in required if c not in reader.fieldnames]
            if missing:
                report.errors.append(f"{table}.csv: нет колонок {', '.join(missing)}")
                continue
            count, errors_before = 0, len(report.errors)
            for line_no, row in enumerate(reader, start=2):
                rec = _coerce(table, line_no, row, report)
                if rec is None:
                    continue
                params = {c: rec.get(c) for c in required}
                try:
                    conn.execute(sql, params)
                except sqlite3.IntegrityError as exc:
                    hint = " — смены нет в shifts.csv, загрузите его вместе с этим файлом" if "FOREIGN KEY" in str(exc) else ""
                    report.errors.append(f"{table}.csv, строка {line_no}: {exc}{hint}")
                    continue
                report.shift_ids.add(rec["shift_id"])
                count += 1
            file_errors = report.errors[errors_before:]
            if len(file_errors) > MAX_ERRORS_PER_FILE:
                report.errors[errors_before:] = file_errors[:MAX_ERRORS_PER_FILE] + [
                    f"{table}.csv: и ещё {len(file_errors) - MAX_ERRORS_PER_FILE} строк с ошибками"]
            report.rows[table] = count
    return report


def import_directory(conn: sqlite3.Connection, directory: Path) -> ImportReport:
    sources = {
        t: decode_csv((directory / f"{t}.csv").read_bytes())
        for t in ORDER if (directory / f"{t}.csv").exists()
    }
    return import_tables(conn, sources)
