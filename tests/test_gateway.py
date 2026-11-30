"""Шлюз OPC UA → OEE: перевод тегов станка в события, буфер при обрыве сети, перезапуск посреди смены
и сквозная проверка с настоящим сервером OPC UA (имитатор контроллера ТПА)."""
from __future__ import annotations

import asyncio
import json
import socket
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import config
from gateway.opcua_gateway import Gateway, Outbox, Schedule, Translator

TZ = timezone(timedelta(hours=5))
CFG = {
    "machine_id": "TPA-01", "utc_offset": 5, "product": "Корпус", "ideal_cycle_s": 30,
    "active_cavities": 2, "target_good": 100,
    "shifts": [{"start": "08:00", "end": "09:00", "breaks": [["08:30", "08:40"]]}],
    "state_map": {"true": "RUN", "false": "STOP"},
    "alarm_texts": {"17": "Зафиксировано падение давления в контуре"},
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.sqlite3")
    from app.main import app
    with TestClient(app) as c:
        yield c


def poster(client):
    return lambda ev: client.post("/api/events", json=ev).status_code


def at(hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 12, 1, hh, mm, ss, tzinfo=TZ)


def test_schedule_night_shift_and_breaks():
    sch = Schedule({**CFG, "shifts": [{"start": "20:00", "end": "08:00", "breaks": [["23:50", "00:20"]]}]}, "TPA-01", TZ)
    sh = sch.current(datetime(2026, 12, 2, 3, 0, tzinfo=TZ))
    assert sh.shift_id == "TPA-01-20261201-2000"
    assert sh.planned_seconds == 12 * 3600 - 30 * 60
    assert sh.in_break(datetime(2026, 12, 2, 0, 10, tzinfo=TZ))
    assert sch.current(datetime(2026, 12, 2, 8, 0, tzinfo=TZ)) is None          # между сменами
    assert sch.current(datetime(2026, 12, 2, 20, 0, tzinfo=TZ)).shift_id == "TPA-01-20261202-2000"


def test_tags_become_a_correct_shift(client):
    """Час работы ТПА по снимкам тегов раз в 10 с: работа, авария, плановый перерыв, обрыв связи."""
    sh = Schedule(CFG, "TPA-01", TZ).current(at(8, 0))
    tr = Translator("TPA-01", CFG["state_map"], CFG["alarm_texts"])
    send = poster(client)
    events = tr.start_shift(sh, at(8, 0))
    counter, run_s = 1000, 0                       # счётчик в контроллере сквозной, не с нуля
    t = at(8, 0)
    while t < at(9, 0):
        minute = (t - at(8, 0)).total_seconds() / 60
        if 50 <= minute < 55:
            values = None                          # контроллер не отвечает
        else:
            running = not (20 <= minute < 40)      # 08:20-08:30 авария, 08:30-08:40 стоит в перерыв
            values = {"state": running, "cycle_counter": counter + run_s // 30, "cycle_time": 30.0,
                      "cavities": 2, "alarm": 17 if 20 <= minute < 30 else 0}
        events += tr.on_sample(t, values)
        if values is not None and values["state"]:
            run_s += 10
        elif values is None:
            run_s += 10                            # станок работал, мы просто не видели
        t += timedelta(seconds=10)
    events += tr.end_shift(at(9, 0))
    assert all(send(ev) == 200 for ev in events)

    states = [e["state"] for e in events if e["type"] == "state"]
    assert states == ["RUN", "STOP", "BREAK", "RUN", "NO_SIGNAL", "RUN"]
    assert [e["message"] for e in events if e["type"] == "message"] == ["Зафиксировано падение давления в контуре"]

    r = client.get(f"/api/shifts/{sh.shift_id}").json()
    tm = r["time"]
    assert tm["planned_minutes"] == 50
    assert (tm["run_minutes"], tm["stop_minutes"], tm["no_signal_minutes"]) == (35, 10, 5)
    stop = r["stops"][0]
    assert stop["minutes"] == 10 and stop["ai"]["category"] == "breakdown"
    assert [m["message"] for m in stop["messages"]] == ["Зафиксировано падение давления в контуре"]
    # 08:00-08:20 - 40 циклов, 08:40-08:55 - 30 (циклы, пропущенные при обрыве, приходят с первым
    # опросом после восстановления связи), 08:55-08:59:50 - 9; цикл, закончившийся ровно в 09:00,
    # увидит первый опрос следующей смены
    cycles = [e for e in events if e["type"] == "cycle"]
    assert len(cycles) == 79 and [c["cycle_no"] for c in cycles] == list(range(1, 80))
    assert sum(c["produced"] for c in cycles) == 158


def test_outbox_keeps_events_while_service_is_down(tmp_path):
    path = tmp_path / "outbox.jsonl"
    down = {"on": True}
    got = []

    def post(ev):
        if down["on"]:
            raise OSError("connection refused")
        got.append(ev["n"])
        return 200

    box = Outbox(path, post)
    assert box.send([{"n": 1}, {"n": 2}]) == 2
    # шлюз перезапустили, пока сервис лежал: очередь читается с диска
    box = Outbox(path, post)
    down["on"] = False
    assert box.send([{"n": 3}]) == 0
    assert got == [1, 2, 3]
    assert path.read_text(encoding="utf-8") == ""


def test_bad_event_does_not_block_queue(tmp_path):
    box = Outbox(tmp_path / "o.jsonl", lambda ev: 422 if ev["n"] == 1 else 200)
    assert box.send([{"n": 1}, {"n": 2}]) == 0


def test_restart_mid_shift_continues(client, tmp_path):
    clock = {"t": at(8, 0)}
    state = tmp_path / "state.json"
    values = {"state": True, "cycle_counter": 10, "cycle_time": 30.0, "cavities": 2, "alarm": ""}

    def make():
        gw = Gateway(CFG, Outbox(tmp_path / "o.jsonl", poster(client)), state, clock=lambda: clock["t"])

        async def read():
            return dict(values)
        gw.read = read
        return gw

    gw = make()
    first = asyncio.run(gw.step())
    assert [e["type"] for e in first] == ["shift_start", "state"]
    clock["t"], values["cycle_counter"] = at(8, 1), 12
    asyncio.run(gw.step())

    gw = make()                                    # перезапуск шлюза
    clock["t"], values["cycle_counter"] = at(8, 2), 14
    again = asyncio.run(gw.step())
    assert [e["type"] for e in again] == ["cycle", "cycle"]
    assert [e["cycle_no"] for e in again] == [3, 4]
    assert json.loads(state.read_text(encoding="utf-8"))["cycle_no"] == 4
    r = client.get("/api/shifts/TPA-01-20261201-0800").json()
    assert r["output"]["produced"] == 8


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_end_to_end_with_opcua_server(client, tmp_path):
    """Настоящий сервер OPC UA (имитатор ТПА) → шлюз → OEE-сервис."""
    pytest.importorskip("asyncua")
    from gateway.tpa_simulator import build_server, write

    endpoint = f"opc.tcp://127.0.0.1:{_free_port()}/tpa/"
    clock = {"t": at(8, 0)}

    async def scenario():
        server, tags = await build_server(endpoint)
        await server.start()
        ns = await server.get_namespace_index("urn:kdr:tpa-simulator")
        nodes = {k: f"ns={ns};s=TPA01.{n}" for k, n in
                 [("state", "State"), ("cycle_counter", "CycleCounter"), ("cycle_time", "LastCycleTime"),
                  ("cavities", "ActiveCavities"), ("alarm", "AlarmText")]}
        cfg = {**CFG, "opcua_url": endpoint, "nodes": nodes, "timeout_s": 2}
        gw = Gateway(cfg, Outbox(tmp_path / "o.jsonl", poster(client)), tmp_path / "s.json",
                     clock=lambda: clock["t"])
        log = []
        try:
            log += await gw.step()                                   # 08:00 начало смены, RUN
            await write(tags, "cycle_counter", 20)
            await write(tags, "cycle_time", 31.5)
            clock["t"] = at(8, 10)
            log += await gw.step()                                   # 20 циклов
            await write(tags, "state", False)
            await write(tags, "alarm", "Нижний уровень в бункере")
            clock["t"] = at(8, 15)
            log += await gw.step()                                   # остановка и авария
            await write(tags, "state", True)
            await write(tags, "alarm", "")
            clock["t"] = at(8, 25)
            log += await gw.step()                                   # снова работа
        finally:
            await server.stop()
        clock["t"] = at(8, 27)
        log += await gw.step()                                       # контроллер пропал
        await gw.disconnect()
        return log

    log = asyncio.run(scenario())
    kinds = [(e["type"], e.get("state") or e.get("message") or "") for e in log if e["type"] != "cycle"]
    assert kinds == [("shift_start", ""), ("state", "RUN"), ("state", "STOP"),
                     ("message", "Нижний уровень в бункере"), ("state", "RUN"), ("state", "NO_SIGNAL")]
    cycles = [e for e in log if e["type"] == "cycle"]
    assert len(cycles) == 20 and cycles[-1]["duration_s"] == 31.5 and cycles[-1]["cycle_no"] == 20

    r = client.get("/api/shifts/TPA-01-20261201-0800").json()
    stop = r["stops"][0]
    assert stop["minutes"] == 10 and stop["ai"]["category"] == "material"
    assert r["output"]["produced"] == 40


def test_shift_handover_keeps_cycles(client, tmp_path):
    """Смена сразу за сменой: цикл на стыке попадает в новую смену, а не теряется."""
    cfg = {**CFG, "shifts": [{"start": "08:00", "end": "09:00"}, {"start": "09:00", "end": "10:00"}]}
    clock = {"t": at(8, 59, 50)}
    values = {"state": True, "cycle_counter": 10, "cycle_time": 30.0, "cavities": 2, "alarm": ""}
    gw = Gateway(cfg, Outbox(tmp_path / "o.jsonl", poster(client)), tmp_path / "s.json", clock=lambda: clock["t"])

    async def read():
        return dict(values)
    gw.read = read
    asyncio.run(gw.step())
    clock["t"], values["cycle_counter"] = at(9, 0, 10), 11
    evs = asyncio.run(gw.step())
    assert [(e["type"], e["shift_id"][-4:]) for e in evs] == [
        ("shift_end", "0800"), ("shift_start", "0900"), ("cycle", "0900"), ("state", "0900")]
    assert evs[0]["time"].endswith("09:00:00+05:00")
