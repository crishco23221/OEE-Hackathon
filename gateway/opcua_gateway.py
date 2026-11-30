"""Шлюз OPC UA → OEE-сервис: читает теги контроллера ТПА и отправляет события в POST /api/events.

    pip install -r gateway/requirements.txt
    python -m gateway.opcua_gateway --config gateway/config.example.json

Что читает со станка (адреса тегов задаются в конфиге, у каждого завода свои):
  state          работа / остановка (bool, число или текст; перевод в RUN/STOP - через state_map)
  cycle_counter  счётчик циклов (растёт на 1 за каждый впрыск)
  cycle_time     длительность последнего цикла, с (необязательно)
  cavities       сколько гнёзд формы работает (необязательно, иначе берётся из плана смены)
  alarm          текст или код аварии (необязательно; коды переводятся в текст через alarm_texts)

Что шлёт в OEE-сервис - те же события, что и эмулятор:
  shift_start / shift_end по графику смен из конфига (план выпуска, продукт, перерывы - из конфига или MES),
  state при каждой смене состояния (остановка в плановый перерыв - BREAK, потеря связи - NO_SIGNAL),
  cycle на каждый прирост счётчика, message на каждую новую аварию.
Брак станок не знает: сводку ОТК по-прежнему загружают файлом quality.csv.

Надёжность:
  - связь с контроллером пропала → в OEE уходит NO_SIGNAL, шлюз переподключается сам;
  - OEE-сервис недоступен → события копятся в файле outbox.jsonl и уходят, когда сервис вернётся;
  - шлюз перезапустили посреди смены → номера записей и счётчики продолжаются из state.json,
    смена не начинается заново.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("gateway")

MAX_CYCLES_PER_SAMPLE = 500   # защита от ошибки в адресе тега: счётчик «прыгнул» на миллионы


# ---------------------------------------------------------------- график смен

@dataclass
class Shift:
    shift_id: str
    product: str
    start: datetime
    end: datetime
    ideal_cycle_s: float
    active_cavities: int
    target_good: int
    breaks: list[tuple[datetime, datetime]] = field(default_factory=list)

    @property
    def planned_seconds(self) -> int:
        total = (self.end - self.start).total_seconds()
        return int(total - sum((b - a).total_seconds() for a, b in self.breaks))

    def in_break(self, t: datetime) -> bool:
        return any(a <= t < b for a, b in self.breaks)


def _at(d: date, hhmm: str, tz) -> datetime:
    return datetime.combine(d, time.fromisoformat(hhmm), tz)


class Schedule:
    """График смен из конфига: смены с временем начала и конца, ночная смена может переходить через полночь."""

    def __init__(self, cfg: dict, machine_id: str, tz) -> None:
        self.cfg, self.machine_id, self.tz = cfg, machine_id, tz

    def _build(self, d: date, s: dict) -> Shift:
        start, end = _at(d, s["start"], self.tz), _at(d, s["end"], self.tz)
        if end <= start:
            end += timedelta(days=1)
        breaks = []
        for a, b in s.get("breaks", []):
            ba = _at(d, a, self.tz)
            if ba < start:
                ba += timedelta(days=1)
            bb = ba + (_at(d, b, self.tz) - _at(d, a, self.tz)) % timedelta(days=1)
            breaks.append((ba, bb))
        get = lambda k: s.get(k, self.cfg.get(k))
        return Shift(f"{self.machine_id}-{start:%Y%m%d-%H%M}", str(get("product")), start, end,
                     float(get("ideal_cycle_s")), int(get("active_cavities")), int(get("target_good")), breaks)

    def current(self, now: datetime) -> Shift | None:
        for d in (now.date() - timedelta(days=1), now.date()):
            for s in self.cfg["shifts"]:
                sh = self._build(d, s)
                if sh.start <= now < sh.end:
                    return sh
        return None


# ---------------------------------------------------------------- перевод тегов в события

class Translator:
    """Чистая логика без сети: снимок тегов в момент now → список событий для /api/events."""

    def __init__(self, machine_id: str, state_map: dict[str, str] | None = None,
                 alarm_texts: dict[str, str] | None = None) -> None:
        self.machine_id = machine_id
        self.state_map = {str(k).lower(): v for k, v in (state_map or {}).items()}
        self.alarm_texts = {str(k): v for k, v in (alarm_texts or {}).items()}
        self.shift: Shift | None = None
        self.state: str | None = None
        self.counter: int | None = None
        self.cycle_no = 0
        self.n_state = 0
        self.n_msg = 0
        self.alarm = ""

    # --- сохранение между перезапусками
    def dump(self) -> dict:
        return {"shift_id": self.shift.shift_id if self.shift else None, "state": self.state,
                "counter": self.counter, "cycle_no": self.cycle_no, "n_state": self.n_state,
                "n_msg": self.n_msg, "alarm": self.alarm}

    def restore(self, saved: dict, shift: Shift) -> bool:
        """Продолжить смену после перезапуска шлюза. False - сохранено для другой смены."""
        if saved.get("shift_id") != shift.shift_id:
            return False
        self.shift = shift
        for k in ("state", "counter", "cycle_no", "n_state", "n_msg", "alarm"):
            setattr(self, k, saved.get(k, getattr(self, k)))
        return True

    # --- события
    def _ev(self, etype: str, t: datetime, **kw: Any) -> dict:
        return {"type": etype, "machine_id": self.machine_id, "shift_id": self.shift.shift_id,
                "time": t.isoformat(timespec="seconds"), **kw}

    def start_shift(self, shift: Shift, now: datetime, keep_counter: bool = False) -> list[dict]:
        self.shift, self.state, self.cycle_no, self.n_state, self.n_msg, self.alarm = shift, None, 0, 0, 0, ""
        # счётчик в контроллере сквозной. Смена сразу за сменой - продолжаем считать от прошлого опроса,
        # циклы на стыке уйдут в новую смену. После перерыва между сменами - новая точка отсчёта.
        if not keep_counter:
            self.counter = None
        info = {"product": shift.product, "start": shift.start.isoformat(timespec="seconds"),
                "end": shift.end.isoformat(timespec="seconds"), "planned_seconds": shift.planned_seconds,
                "ideal_cycle_s": shift.ideal_cycle_s, "active_cavities": shift.active_cavities,
                "target_good": shift.target_good}
        brk = [{"start": a.isoformat(timespec="seconds"), "end": b.isoformat(timespec="seconds")}
               for a, b in shift.breaks]
        return [self._ev("shift_start", now, shift=info, breaks=brk)]

    def end_shift(self, t: datetime) -> list[dict]:
        evs = [self._ev("shift_end", t)]
        self.shift, self.state = None, None
        return evs

    def map_state(self, raw: Any) -> str:
        key = str(raw).strip().lower()
        if key in self.state_map:
            return self.state_map[key]
        if key in ("run", "stop", "break", "no_signal"):
            return key.upper()
        if key in ("true", "1"):
            return "RUN"
        if key in ("false", "0", "", "none"):
            return "STOP"
        raise ValueError(f"не знаю, что значит состояние станка {raw!r} - добавьте его в state_map")

    def on_sample(self, now: datetime, values: dict[str, Any] | None) -> list[dict]:
        """values=None - контроллер не ответил (нет связи)."""
        if self.shift is None:
            return []
        evs: list[dict] = []
        if values is None:
            new_state = "NO_SIGNAL"
        else:
            # сначала циклы: цикл, закончившийся в момент остановки, относится к работе
            counter = values.get("cycle_counter")
            if counter is not None:
                counter = int(counter)
                if self.counter is not None and counter > self.counter:
                    k = counter - self.counter
                    if k > MAX_CYCLES_PER_SAMPLE:
                        log.warning("счётчик циклов вырос на %s за один опрос - пропускаю, проверьте тег", k)
                    else:
                        dur = float(values.get("cycle_time") or self.shift.ideal_cycle_s)
                        cav = int(values.get("cavities") or self.shift.active_cavities)
                        for _ in range(k):
                            self.cycle_no += 1
                            evs.append(self._ev("cycle", now, cycle_no=self.cycle_no, duration_s=dur, produced=cav))
                # меньше прежнего - контроллер перезагрузили: просто берём новую точку отсчёта
                self.counter = counter
            new_state = self.map_state(values.get("state"))
            if new_state == "STOP" and self.shift.in_break(now):
                new_state = "BREAK"
        if new_state != self.state:
            self.n_state += 1
            evs.append(self._ev("state", now, record_id=f"{self.shift.shift_id}:G{self.n_state}", state=new_state))
            self.state = new_state
        if values is not None:
            raw = values.get("alarm")
            text = "" if raw in (None, 0, "0") else str(raw).strip()
            text = self.alarm_texts.get(text, text)
            if text and text != self.alarm:
                self.n_msg += 1
                evs.append(self._ev("message", now, record_id=f"{self.shift.shift_id}:A{self.n_msg}", message=text))
            self.alarm = text
        return evs


# ---------------------------------------------------------------- доставка с буфером на диске

class Outbox:
    """Очередь событий в файле: ничего не теряется, пока OEE-сервис недоступен."""

    def __init__(self, path: Path, post: Callable[[dict], int]) -> None:
        self.path, self.post = path, post
        self.queue: list[dict] = []
        if path.exists():
            self.queue = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in self.queue), encoding="utf-8")

    def send(self, events: list[dict]) -> int:
        """Ставит события в очередь и отправляет всё, что можно. Возвращает, сколько осталось в очереди."""
        self.queue.extend(events)
        sent = 0
        for ev in self.queue:
            try:
                code = self.post(ev)
            except OSError as exc:       # сеть, DNS, отказ соединения
                log.warning("OEE-сервис недоступен (%s), в очереди %s событий", exc, len(self.queue) - sent)
                break
            if code == 422:              # событие испорчено - не блокируем остальные
                log.error("событие отклонено сервисом: %s", ev)
            elif code >= 400:
                log.warning("OEE-сервис ответил %s, повторю позже", code)
                break
            sent += 1
        self.queue = self.queue[sent:]
        if events or sent:
            self._save()
        return len(self.queue)


def http_poster(base_url: str, token: str) -> Callable[[dict], int]:
    import httpx

    client = httpx.Client(base_url=base_url, timeout=10, headers={"X-Events-Token": token} if token else {})

    def post(ev: dict) -> int:
        try:
            return client.post("/api/events", json=ev).status_code
        except httpx.TransportError as exc:
            raise OSError(str(exc)) from exc
    return post


# ---------------------------------------------------------------- работа с контроллером

TAGS = ("state", "cycle_counter", "cycle_time", "cavities", "alarm")


class Gateway:
    def __init__(self, cfg: dict, outbox: Outbox, state_path: Path | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.cfg = cfg
        off = cfg.get("utc_offset")
        self.tz = timezone(timedelta(hours=float(off))) if off is not None else datetime.now().astimezone().tzinfo
        self.clock = clock or (lambda: datetime.now(self.tz))
        self.schedule = Schedule(cfg, cfg["machine_id"], self.tz)
        self.tr = Translator(cfg["machine_id"], cfg.get("state_map"), cfg.get("alarm_texts"))
        self.outbox, self.state_path = outbox, state_path
        self.client = None
        self.nodes: dict[str, Any] = {}

    def _saved(self) -> dict:
        if self.state_path and self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {}

    def _persist(self) -> None:
        if self.state_path:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(self.tr.dump(), ensure_ascii=False), encoding="utf-8")

    async def connect(self) -> None:
        from asyncua import Client

        self.client = Client(self.cfg["opcua_url"], timeout=float(self.cfg.get("timeout_s", 4)))
        await self.client.connect()
        self.nodes = {k: self.client.get_node(v) for k, v in self.cfg["nodes"].items() if k in TAGS and v}
        log.info("подключён к %s", self.cfg["opcua_url"])

    async def disconnect(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:  # noqa: BLE001 - соединение уже могло оборваться
                pass
            self.client = None

    async def read(self) -> dict[str, Any] | None:
        """Снимок всех тегов одним запросом. None - нет связи."""
        if self.client is None:
            try:
                await self.connect()
            except Exception as exc:  # noqa: BLE001 - asyncua бросает разные исключения на обрыв
                log.warning("нет связи с контроллером: %s", exc)
                await self.disconnect()
                return None
        try:
            keys = list(self.nodes)
            vals = await self.client.read_values([self.nodes[k] for k in keys])
            return dict(zip(keys, vals))
        except Exception as exc:  # noqa: BLE001
            log.warning("связь с контроллером потеряна: %s", exc)
            await self.disconnect()
            return None

    async def step(self) -> list[dict]:
        """Один опрос: границы смены, чтение тегов, события, отправка."""
        now = self.clock()
        shift = self.schedule.current(now)
        evs: list[dict] = []
        ended = False
        if self.tr.shift and (shift is None or shift.shift_id != self.tr.shift.shift_id):
            ended = True
            evs += self.tr.end_shift(min(now, self.tr.shift.end))
        if shift and self.tr.shift is None:
            saved = self._saved()
            if ended or not self.tr.restore(saved, shift):
                evs += self.tr.start_shift(shift, now, keep_counter=ended)
            else:
                log.info("продолжаю смену %s после перезапуска", shift.shift_id)
        if self.tr.shift is not None:
            evs += self.tr.on_sample(now, await self.read())
        self.outbox.send(evs)
        self._persist()
        return evs

    async def run_forever(self) -> None:
        poll = float(self.cfg.get("poll_s", 1))
        retry = float(self.cfg.get("reconnect_s", 5))
        try:
            while True:
                await self.step()
                # нет связи - не долбим контроллер каждые полсекунды
                await asyncio.sleep(poll if self.client is not None or self.tr.shift is None else max(poll, retry))
        finally:
            await self.disconnect()


def main() -> None:
    p = argparse.ArgumentParser(description="Шлюз OPC UA → OEE-сервис")
    p.add_argument("--config", type=Path, default=Path(__file__).with_name("config.example.json"))
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("asyncua").setLevel(logging.ERROR)
    cfg = json.loads(a.config.read_text(encoding="utf-8"))
    work = Path(cfg.get("work_dir", "gateway_data"))
    token = os.environ.get("OEE_EVENTS_TOKEN", "")   # ключ шлюза - только из переменной окружения
    outbox = Outbox(work / "outbox.jsonl", http_poster(cfg["oee_url"], token))
    gw = Gateway(cfg, outbox, work / "state.json")
    log.info("шлюз %s: %s → %s/api/events, опрос раз в %s с", cfg["machine_id"], cfg["opcua_url"],
             cfg["oee_url"], cfg.get("poll_s", 1))
    try:
        asyncio.run(gw.run_forever())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
