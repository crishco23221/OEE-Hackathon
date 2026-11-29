"""Сводка по дням: OEE, план/факт и простой по причинам за каждый день и по каждой смене.

OEE дня считается не простым средним по сменам, а взвешенно по наблюдаемому плановому времени
(работа + остановки, то есть время, по которому есть данные):
    OEE дня = Σ(OEE смены × наблюдаемое время смены) / Σ наблюдаемое время.
При полном покрытии это доля теоретически возможного выпуска, которую составили годные изделия
за день; для одной смены — ровно её OEE (S01: 76 %). Минуты без связи, как и в OEE смены,
не засчитываются потерями — о них предупреждает флаг incomplete_data.
Недовыпуск дня — сумма недовыпусков смен: перевыполнение на одном станке
не скрывает отставание на другом.
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from . import config
from .oee import UNCLASSIFIED, compute
from .repository import load_shift


def _shift_summary(rep: dict) -> dict:
    sh, o, k, t = rep["shift"], rep["output"], rep["oee"], rep["time"]
    pending = sum(1 for s in rep["stops"] if s["category"] == UNCLASSIFIED)
    return {
        "shift_id": sh["shift_id"], "machine_id": sh["machine_id"], "product": sh["product"],
        "start": sh["start"], "end": sh["end"],
        "oee": k["oee"], "availability": k["availability"],
        "performance": k["performance"], "quality": k["quality"],
        "target_good": o["target_good"], "good": o["good"], "produced": o["produced"],
        "rejected": o["rejected"], "shortfall": o["shortfall"],
        "stops": len(rep["stops"]), "stop_minutes": t["stop_minutes"],
        "coverage": t["coverage"], "pending_stops": pending,
        "downtime": {c["category"]: c["minutes"] for c in rep["downtime_by_category"]},
        "_observed_s": (t["run_minutes"] + t["stop_minutes"]) * 60,
    }


def daily_summary(conn: sqlite3.Connection, machine_id: str | None = None) -> dict:
    sql = "SELECT shift_id FROM shifts WHERE source = 'csv'"
    args: list = []
    if machine_id:
        sql += " AND machine_id = ?"
        args.append(machine_id)
    shift_ids = [r[0] for r in conn.execute(sql + " ORDER BY start, machine_id", args).fetchall()]

    by_day: dict[str, list[dict]] = defaultdict(list)
    for sid in shift_ids:
        data = load_shift(conn, sid)
        if data is None:
            continue
        s = _shift_summary(compute(data))
        by_day[s["start"][:10]].append(s)

    days = []
    for day, shifts in sorted(by_day.items()):
        downtime: dict[str, float] = defaultdict(float)
        for s in shifts:
            for cat, minutes in s["downtime"].items():
                downtime[cat] += minutes
        rated = [s for s in shifts if s["oee"] is not None and s["_observed_s"] > 0]
        observed = sum(s["_observed_s"] for s in rated)
        days.append({
            "date": day,
            "oee": sum(s["oee"] * s["_observed_s"] for s in rated) / observed if observed else None,
            "target_good": sum(s["target_good"] for s in shifts),
            "good": sum(s["good"] for s in shifts),
            "rejected": sum(s["rejected"] for s in shifts),
            "shortfall": sum(s["shortfall"] for s in shifts),
            "stop_minutes": round(sum(s["stop_minutes"] for s in shifts), 2),
            "pending_stops": sum(s["pending_stops"] for s in shifts),
            "incomplete_data": any((s["coverage"] or 0) < 0.999 for s in shifts),
            "downtime": {k: round(v, 2) for k, v in sorted(downtime.items(), key=lambda kv: -kv[1])},
            "shifts": [{k: v for k, v in s.items() if not k.startswith("_")} for s in shifts],
        })

    machines = [r[0] for r in conn.execute(
        "SELECT DISTINCT machine_id FROM shifts WHERE source = 'csv' ORDER BY machine_id").fetchall()]
    return {"machine_id": machine_id, "machines": machines, "days": days,
            "categories": {**config.CATEGORIES, UNCLASSIFIED: "Требует уточнения"}}
