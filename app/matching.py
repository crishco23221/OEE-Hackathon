"""Сопоставление остановки (STOP) с сообщениями контроллера и заметками мастера.

Правила (из памятки к данным):
  * сообщение относится к остановке, если его время попадает в [start, end) STOP того же станка и смены;
  * заметка относится к остановке, если её интервал пересекается с STOP хотя бы частично;
    если заметка пересекает несколько остановок, она показывается у каждой из них (мастер видит её везде),
    а основной считается та остановка, с которой пересечение больше (primary=True). ИИ берёт заметку
    в разбор остановки, если она для неё основная или если своей заметки у остановки нет.
Минуты простоя всегда берутся по границам STOP, а не по заметке.
"""
from __future__ import annotations

from .timeutil import overlap_seconds, parse_ts


def match_stops(states: list[dict], messages: list[dict], notes: list[dict]) -> dict[str, dict]:
    stops = [s for s in states if s["state"] == "STOP" and s.get("end")]
    result: dict[str, dict] = {s["record_id"]: {"messages": [], "notes": []} for s in stops}
    spans = [(s["record_id"], parse_ts(s["start"]), parse_ts(s["end"])) for s in stops]

    for m in messages:
        t = parse_ts(m["time"])
        for rid, start, end in spans:
            if start <= t < end:
                result[rid]["messages"].append(m)
                break

    for n in notes:
        n_start, n_end = parse_ts(n["start"]), parse_ts(n["end"])
        hits = [(rid, overlap_seconds(start, end, n_start, n_end)) for rid, start, end in spans]
        hits = [(rid, ov) for rid, ov in hits if ov > 0]
        if not hits:
            continue
        best = max(hits, key=lambda h: h[1])[0]
        for rid, ov in hits:
            result[rid]["notes"].append({**n, "overlap_s": ov, "primary": rid == best, "shared": len(hits) > 1})
    return result


def notes_for_ai(notes: list[dict]) -> list[dict]:
    """Заметки, по которым ИИ разбирает остановку: основные, а если их нет - заметки соседней остановки."""
    return [n for n in notes if n.get("primary", True)] or notes
