"""Повторяемость причин остановок на станке: та же причина в других сменах того же станка.

Для каждой причины, которая есть в смене, считаем по всем сменам этого станка:
сколько остановок с этой причиной, в скольких сменах, сколько минут. Причина остановки -
действующая (решение мастера важнее вывода ИИ, см. oee.effective_category); остановки,
ждущие уточнения, не считаются. Минуты - по границам STOP, как и везде.

Причина, повторившаяся в двух и более сменах, - системная: её надо устранять, а не разбирать
каждый раз заново. Поэтому к ней добавляем адресата: кому передать.
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from . import config
from .oee import UNCLASSIFIED, effective_category
from .repository import list_shifts, load_shift
from .timeutil import parse_ts

# Кому передать повторяющуюся причину (рекомендация для мастера и начальника цеха).
ACTION = {
    "breakdown": "передать механикам: проверить узел и включить в план ТО",
    "material": "передать складу и снабжению: подавать сырьё до остановки, держать запас в бункере",
    "changeover": "передать технологу: сократить переналадку (заготовить оснастку и параметры заранее)",
    "other": "разобрать с мастером: причина не названа, её надо записывать",
}


def machine_recurrence(conn: sqlite3.Connection, machine_id: str) -> dict[str, dict]:
    """Причина -> {stops, minutes, shifts: [shift_id]} по всем сменам станка."""
    out: dict[str, dict] = defaultdict(lambda: {"stops": 0, "seconds": 0.0, "shifts": []})
    shifts = [s for s in list_shifts(conn) if s["machine_id"] == machine_id]
    for s in shifts:
        data = load_shift(conn, s["shift_id"])
        for st in data.states:
            if st["state"] != "STOP" or not st.get("end"):
                continue
            category, _ = effective_category(st["record_id"], data)
            if category == UNCLASSIFIED:
                continue
            rec = out[category]
            rec["stops"] += 1
            rec["seconds"] += (parse_ts(st["end"]) - parse_ts(st["start"])).total_seconds()
            if s["shift_id"] not in rec["shifts"]:
                rec["shifts"].append(s["shift_id"])
    return {"total_shifts": len(shifts), "by_category": dict(out)}


def for_shift(conn: sqlite3.Connection, report: dict) -> list[dict]:
    """Повторяемость причин, встретившихся в этой смене, - для отчёта смены."""
    rec = machine_recurrence(conn, report["shift"]["machine_id"])
    present = {s["category"] for s in report["stops"]} - {UNCLASSIFIED}
    items = []
    for cat in present:
        r = rec["by_category"].get(cat)
        if not r:
            continue
        repeats = len(r["shifts"]) >= 2
        items.append({
            "category": cat,
            "label": config.CATEGORIES[cat],
            "stops": r["stops"],
            "minutes": round(r["seconds"] / 60, 2),
            "shifts": r["shifts"],
            "shift_count": len(r["shifts"]),
            "total_shifts": rec["total_shifts"],
            "repeats": repeats,
            "action": ACTION[cat] if repeats else None,
        })
    return sorted(items, key=lambda x: (-x["shift_count"], -x["minutes"]))
