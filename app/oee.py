"""Расчёт OEE и разбор потерь смены.

Формулы (контрольная смена S01):
  Плановое время      = planned_seconds (перерыв уже вычтен)            450 мин
  Время работы        = Σ RUN                                           400 мин
  Доступность         = работа / наблюдаемое плановое время              88,89 %
  Производительность  = выпуск × (идеальный цикл / гнёзда) / работа      90 %
  Качество            = годные / выпуск                                  95 %
  OEE                 = Д × П × К = годные × идеал.время_изделия / план  76 %

Наблюдаемое плановое время = RUN + STOP. Интервалы NO_SIGNAL и не покрытые журналом
минуты считаются «нет данных»: они выводятся отдельно как покрытие данными и не
приписываются ни работе, ни простою.

Потери в штуках до теоретического максимума складываются точно:
  теор. максимум - годные = простои + нет данных + замедление + брак.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from . import config, whatif
from .matching import match_stops
from .repository import ShiftData
from .timeutil import overlap_seconds, parse_ts

UNCLASSIFIED = "unclassified"


def _ratio(num: float, den: float) -> float | None:
    return num / den if den > 0 else None


def effective_category(stop_id: str, data: ShiftData) -> tuple[str, str]:
    """Действующая категория остановки и её источник: решение мастера важнее вывода ИИ."""
    if stop_id in data.decisions:
        return data.decisions[stop_id]["category"], "master"
    a = data.analysis.get(stop_id)
    if a and not a["needs_clarification"]:
        return a["ai_category"], "ai"
    return UNCLASSIFIED, "pending"


def _slow_series(cycles: list[dict], ideal_cycle_s: float) -> tuple[list[dict], float, int]:
    """Серии подряд идущих замедленных циклов и суммарные потерянные секунды."""
    threshold = ideal_cycle_s * config.SLOW_CYCLE_FACTOR
    series, current = [], None
    lost, slow_count = 0.0, 0
    for c in cycles:
        if c["duration_s"] > threshold:
            slow_count += 1
            lost += c["duration_s"] - ideal_cycle_s
            if current is None:
                current = {"from_cycle": c["cycle_no"], "to_cycle": c["cycle_no"],
                           "end": c["end"], "count": 0, "total_s": 0.0}
            current["to_cycle"] = c["cycle_no"]
            current["end"] = c["end"]
            current["count"] += 1
            current["total_s"] += c["duration_s"]
        elif current is not None:
            series.append(current)
            current = None
    if current is not None:
        series.append(current)
    for s in series:
        s["avg_cycle_s"] = round(s["total_s"] / s["count"], 2)
        s["lost_s"] = round(s["total_s"] - s["count"] * ideal_cycle_s, 1)
        del s["total_s"]
    return series, lost, slow_count


def compute(data: ShiftData, as_of: datetime | None = None) -> dict:
    shift = data.shift
    shift_start, shift_end = parse_ts(shift["start"]), parse_ts(shift["end"])
    in_progress = any(s.get("end") is None for s in data.states) or (as_of is not None and as_of < shift_end)
    horizon = min(shift_end, as_of) if as_of else shift_end
    warnings: list[str] = []

    # --- время по состояниям, обрезанное границами смены (и текущим моментом для живой смены)
    totals: dict[str, float] = defaultdict(float)
    timeline = []
    for s in data.states:
        start = parse_ts(s["start"])
        end = parse_ts(s["end"]) if s.get("end") else horizon
        dur = overlap_seconds(start, end, shift_start, horizon)
        totals[s["state"]] += dur
        timeline.append({"record_id": s["record_id"], "state": s["state"], "start": s["start"],
                         "end": s.get("end") or horizon.isoformat(), "seconds": dur,
                         "open": s.get("end") is None})

    breaks_s = sum(overlap_seconds(parse_ts(b["start"]), parse_ts(b["end"]), shift_start, horizon)
                   for b in data.breaks)
    if in_progress:
        planned_s = max(0.0, (horizon - shift_start).total_seconds() - breaks_s)
        planned_s = min(planned_s, float(shift["planned_seconds"]))
    else:
        planned_s = float(shift["planned_seconds"])

    run_s, stop_s, no_signal_s = totals["RUN"], totals["STOP"], totals["NO_SIGNAL"]
    observed_s = run_s + stop_s
    uncovered_s = max(0.0, planned_s - observed_s - no_signal_s)
    missing_s = no_signal_s + uncovered_s
    if no_signal_s:
        warnings.append(f"Связь со станком терялась на {no_signal_s / 60:.0f} мин - эти минуты не "
                        f"отнесены ни к работе, ни к простою.")
    if uncovered_s > 1:
        warnings.append(f"{uncovered_s / 60:.0f} мин планового времени не покрыты журналом состояний.")
    if abs(observed_s + no_signal_s - planned_s) > 1 and observed_s + no_signal_s > planned_s:
        warnings.append("Сумма состояний больше планового времени - проверьте planned_seconds и перерывы.")

    # --- выпуск и брак
    cycles_produced = sum(c["produced"] for c in data.cycles)
    q = data.quality
    if q:
        produced, rejected = q["produced"], q["rejected"]
        if q["scope"] == "observed_cycles_only":
            warnings.append("Сводка ОТК охватывает только зарегистрированные циклы, а не всю смену.")
        if cycles_produced and cycles_produced != produced:
            warnings.append(f"Выпуск по циклам ({cycles_produced}) не совпадает со сводкой ОТК ({produced}).")
        quality_final = True
    else:
        produced, rejected = cycles_produced, 0
        quality_final = False
        if data.cycles:
            warnings.append("Сводка ОТК ещё не поступила: брак не учтён, качество предварительное.")
    # Нет ни циклов, ни сводки ОТК: выпуск неизвестен, а не равен нулю. Не выдаём это за «медленную работу».
    no_output_data = not q and not data.cycles
    if no_output_data:
        warnings.append("Нет данных о выпуске: станок не передал ни одного цикла и сводки ОТК нет. "
                        "Время работы и остановки показаны, производительность, качество и OEE посчитать нельзя.")
    good = produced - rejected

    ideal_piece_s = shift["ideal_cycle_s"] / shift["active_cavities"]
    availability = _ratio(run_s, observed_s)
    performance = None if no_output_data else _ratio(produced * ideal_piece_s, run_s)
    quality = _ratio(good, produced)
    if performance is not None and performance > 1.02:
        warnings.append(f"Производительность {performance:.0%} - выпуск больше, чем возможно при идеальном цикле. "
                        "Проверьте идеальный цикл и число гнёзд в задании или сводку ОТК.")
    oee = availability * performance * quality if None not in (availability, performance, quality) else None

    theoretical_max = planned_s / ideal_piece_s
    target = shift["target_good"]
    if in_progress:
        target = round(target * planned_s / shift["planned_seconds"])

    # --- остановки
    matched = match_stops(data.states, data.messages, data.notes)
    stops, by_category = [], defaultdict(float)
    for s in data.states:
        if s["state"] != "STOP" or not s.get("end"):
            continue
        rid = s["record_id"]
        seconds = overlap_seconds(parse_ts(s["start"]), parse_ts(s["end"]), shift_start, horizon)
        category, source = effective_category(rid, data)
        by_category[category] += seconds
        a = data.analysis.get(rid)
        stops.append({
            "record_id": rid, "start": s["start"], "end": s["end"],
            "minutes": round(seconds / 60, 2),
            "messages": matched[rid]["messages"], "notes": matched[rid]["notes"],
            "category": category, "category_source": source,
            "ai": a and {"category": a["ai_category"], "confidence": a["ai_confidence"],
                         "needs_clarification": bool(a["needs_clarification"]),
                         "explanation": a["explanation"], "details_json": a["details_json"]},
            "decision": data.decisions.get(rid),
        })
    open_stop = next((s for s in data.states if s["state"] == "STOP" and s.get("end") is None), None)
    if open_stop:
        sec = overlap_seconds(parse_ts(open_stop["start"]), horizon, shift_start, horizon)
        by_category["in_progress"] += sec

    names = {**config.CATEGORIES, UNCLASSIFIED: "Требует уточнения", "in_progress": "Идёт сейчас"}
    downtime = [{"category": k, "label": names.get(k, k), "minutes": round(v / 60, 2),
                 "pieces": round(v / ideal_piece_s)}
                for k, v in sorted(by_category.items(), key=lambda kv: -kv[1]) if v > 0]

    # --- циклы
    series, slow_lost_s, slow_count = _slow_series(data.cycles, shift["ideal_cycle_s"])

    # --- разбор «почему не выполнили план»: потери в штуках от теоретического максимума
    losses = {
        "downtime": stop_s / ideal_piece_s,
        "no_data": (missing_s + (run_s if no_output_data else 0)) / ideal_piece_s,
        "speed": 0.0 if no_output_data else run_s / ideal_piece_s - produced,
        "quality": rejected,
    }

    rep = {
        "shift": shift,
        "in_progress": in_progress,
        "as_of": horizon.isoformat(),
        "quality_final": quality_final,
        "time": {
            "shift_minutes": round((shift_end - shift_start).total_seconds() / 60, 2),
            "break_minutes": round(breaks_s / 60, 2),
            "planned_minutes": round(planned_s / 60, 2),
            "run_minutes": round(run_s / 60, 2),
            "stop_minutes": round(stop_s / 60, 2),
            "no_signal_minutes": round(no_signal_s / 60, 2),
            "uncovered_minutes": round(uncovered_s / 60, 2),
            "coverage": _ratio(observed_s, planned_s),
        },
        "output": {
            "target_good": target,
            "target_good_full_shift": shift["target_good"],
            "produced": produced,
            "rejected": rejected,
            "good": good,
            "shortfall": max(0, target - good),
            "plan_attainment": _ratio(good, target),
            "theoretical_max": round(theoretical_max, 1),
            "ideal_piece_s": ideal_piece_s,
            "cycles_count": len(data.cycles),
            "cycles_produced": cycles_produced,
            "no_output_data": no_output_data,
        },
        "oee": {"availability": availability, "performance": performance,
                "quality": quality, "oee": oee},
        "losses_pieces": {k: round(v, 1) for k, v in losses.items()},
        "downtime_by_category": downtime,
        "stops": stops,
        "timeline": timeline,
        "breaks": data.breaks,
        "slow_cycles": {"count": slow_count, "lost_minutes": round(slow_lost_s / 60, 2),
                        "threshold_s": shift["ideal_cycle_s"] * config.SLOW_CYCLE_FACTOR,
                        "series": series},
        "cycle_durations": [[c["end"], c["duration_s"]] for c in data.cycles],
        "warnings": warnings,
    }
    # «Что, если»: рычаги потерь и минимальный рецепт выполнения плана (app/whatif.py)
    rep["whatif"] = whatif.build(rep)
    return rep
