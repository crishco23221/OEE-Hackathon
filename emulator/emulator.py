"""Эмулятор одного ТПА: воспроизводит смену из CSV в ускоренном времени
и отправляет события работы, остановок и выпуска в OEE-систему в порядке их возникновения.

    python -m emulator.emulator                       # S01, ускорение ×120 (смена за 4 минуты)
    python -m emulator.emulator --speed 600           # смена за 48 секунд
    python -m emulator.emulator --data data/advanced --source-shift S05 --speed 300

События уходят в POST {url}/api/events. Смена создаётся под именем <source-shift>-LIVE,
чтобы не затирать загруженную из CSV смену и решения мастера по ней.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
# порядок событий с одинаковой меткой времени: цикл, завершившийся в 09:40:00, относится к RUN
# и должен прийти раньше, чем смена состояния на STOP в 09:40:00
PRIORITY = {"shift_start": 0, "cycle": 1, "state": 2, "message": 3, "note": 4, "quality": 5, "shift_end": 6}


def _read(directory: Path, table: str, shift_id: str) -> list[dict]:
    path = directory / f"{table}.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig") as f:
        return [r for r in csv.DictReader(f) if r["shift_id"] == shift_id]


def build_events(directory: Path, source_shift: str, live_shift: str) -> list[dict]:
    shifts = _read(directory, "shifts", source_shift)
    if not shifts:
        sys.exit(f"Смена {source_shift} не найдена в {directory}")
    sh = shifts[0]
    m = sh["machine_id"]
    base = {"machine_id": m, "shift_id": live_shift}
    rid = lambda r: f"{live_shift}:{r}"
    events = [{**base, "type": "shift_start", "time": sh["start"],
               "shift": {k: sh[k] for k in ("product", "start", "end", "planned_seconds",
                                            "ideal_cycle_s", "active_cavities", "target_good")},
               "breaks": [{"start": b["start"], "end": b["end"]} for b in _read(directory, "planned_breaks", source_shift)]}]
    for s in _read(directory, "states", source_shift):
        events.append({**base, "type": "state", "time": s["start"], "record_id": rid(s["record_id"]), "state": s["state"]})
    for c in _read(directory, "cycles", source_shift):
        events.append({**base, "type": "cycle", "time": c["end"], "cycle_no": int(c["cycle_no"]),
                       "duration_s": float(c["duration_s"]), "produced": int(c["produced"])})
    for msg in _read(directory, "messages", source_shift):
        events.append({**base, "type": "message", "time": msg["time"], "record_id": rid(msg["record_id"]),
                       "message": msg["message"]})
    for n in _read(directory, "notes", source_shift):
        # мастер вносит заметку, когда наблюдение закончено
        events.append({**base, "type": "note", "time": n["end"], "record_id": rid(n["record_id"]),
                       "start": n["start"], "end": n["end"], "comment": n["comment"]})
    for q in _read(directory, "quality", source_shift):
        events.append({**base, "type": "quality", "time": sh["end"], "scope": q["scope"],
                       "produced": int(q["produced"]), "rejected": int(q["rejected"])})
    events.append({**base, "type": "shift_end", "time": sh["end"]})
    events.sort(key=lambda e: (e["time"], PRIORITY[e["type"]]))
    return events


def run(url: str, events: list[dict], speed: float, quiet: bool = False, token: str = "") -> None:
    from datetime import datetime
    t0_shift = datetime.fromisoformat(events[0]["time"])
    t0_wall = time.monotonic()
    headers = {"X-Events-Token": token} if token else {}
    with httpx.Client(base_url=url, timeout=10, headers=headers) as client:
        for ev in events:
            due = (datetime.fromisoformat(ev["time"]) - t0_shift).total_seconds() / speed
            delay = due - (time.monotonic() - t0_wall)
            if delay > 0:
                time.sleep(delay)
            r = client.post("/api/events", json=ev)
            r.raise_for_status()
            if not quiet and ev["type"] != "cycle":
                detail = ev.get("state") or ev.get("message") or ev.get("comment") or ""
                print(f"{ev['time'][11:19]}  {ev['type']:<11} {detail}")
    print(f"Готово: отправлено {len(events)} событий.")


def main() -> None:
    p = argparse.ArgumentParser(description="Эмулятор ТПА для OEE-системы")
    p.add_argument("--url", default="http://127.0.0.1:8000")
    p.add_argument("--data", type=Path, default=ROOT / "data" / "basic" / "S01")
    p.add_argument("--source-shift", default="S01")
    p.add_argument("--shift-id", default=None, help="ID живой смены (по умолчанию <source>-LIVE)")
    p.add_argument("--speed", type=float, default=120, help="ускорение времени (×)")
    p.add_argument("--quiet", action="store_true")
    a = p.parse_args()
    events = build_events(a.data, a.source_shift, a.shift_id or f"{a.source_shift}-LIVE")
    print(f"Смена {a.source_shift}: {len(events)} событий, ускорение ×{a.speed:g} "
          f"(≈{480 * 60 / a.speed / 60:.1f} мин). Откройте {a.url} → «Живой поток».")
    run(a.url, events, a.speed, a.quiet, os.environ.get("OEE_EVENTS_TOKEN", ""))


if __name__ == "__main__":
    main()
