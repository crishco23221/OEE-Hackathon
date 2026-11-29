"""Сопоставление остановки (STOP) с сообщениями контроллера и заметками мастера.

Правила (из памятки к данным):
  * сообщение относится к остановке, если его время попадает в [start, end) STOP того же станка и смены;
  * заметка относится к остановке, если её интервал пересекается с STOP хотя бы частично;
    если заметка пересекает несколько остановок, она закрепляется за той, с которой пересечение больше.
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
        best_rid, best_overlap = None, 0.0
        for rid, start, end in spans:
            ov = overlap_seconds(start, end, n_start, n_end)
            if ov > best_overlap:
                best_rid, best_overlap = rid, ov
        if best_rid:
            result[best_rid]["notes"].append({**n, "overlap_s": best_overlap})
    return result
