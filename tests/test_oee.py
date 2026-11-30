"""Проверки по контрольной смене S01 из описания кейса и по крайним случаям из advanced."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import config


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.sqlite3")
    from app.main import app
    with TestClient(app) as c:
        yield c


def test_s01_reference_numbers(client):
    r = client.get("/api/shifts/S01").json()
    k, o, t = r["oee"], r["output"], r["time"]
    assert t["planned_minutes"] == 450
    assert t["run_minutes"] == 400
    assert t["stop_minutes"] == 50
    assert k["availability"] == pytest.approx(400 / 450)
    assert k["performance"] == pytest.approx(0.90)
    assert k["quality"] == pytest.approx(0.95)
    assert k["oee"] == pytest.approx(0.76)
    assert (o["target_good"], o["good"], o["shortfall"], o["rejected"]) == (1500, 1368, 132, 72)
    assert o["theoretical_max"] == 1800
    # потери в штуках складываются ровно в разницу между максимумом и годными
    assert sum(r["losses_pieces"].values()) == pytest.approx(1800 - 1368)


def test_s01_stop_is_matched_and_classified(client):
    r = client.get("/api/shifts/S01").json()
    stop = next(s for s in r["stops"] if s["start"].endswith("09:40:00+05:00"))
    assert stop["minutes"] == 30
    assert [m["record_id"] for m in stop["messages"]] == ["S01-A0"]
    assert [n["record_id"] for n in stop["notes"]] == ["S01-N0"]
    assert stop["ai"]["category"] == "breakdown"
    assert not stop["ai"]["needs_clarification"]
    other = next(s for s in r["stops"] if s["start"].endswith("14:00:00+05:00"))
    assert other["ai"]["category"] == "material"


def test_master_decision_moves_minutes_but_keeps_oee(client):
    before = client.get("/api/shifts/S01").json()
    by_cat = {c["category"]: c["minutes"] for c in before["downtime_by_category"]}
    assert by_cat == {"breakdown": 30, "material": 20}

    after = client.post("/api/stops/S01-D0/decision", json={"category": "changeover"}).json()
    by_cat = {c["category"]: c["minutes"] for c in after["downtime_by_category"]}
    assert by_cat == {"changeover": 30, "material": 20}
    assert sum(by_cat.values()) == 50
    assert after["oee"]["oee"] == pytest.approx(0.76)
    stop = next(s for s in after["stops"] if s["record_id"] == "S01-D0")
    assert stop["category_source"] == "master"

    hist = client.get("/api/stops/S01-D0/decisions").json()
    assert hist[0]["category"] == "changeover"


def test_invalid_category_rejected(client):
    assert client.post("/api/stops/S01-D0/decision", json={"category": "lunch"}).status_code == 422


@pytest.mark.parametrize("shift,stop", [("S04", "S04-D2"), ("S06", "S06-D0"), ("S10", "S10-D2")])
def test_contradiction_asks_to_clarify(client, shift, stop):
    """Станок: защита гидронасоса; мастер: ожидание материала, связь с аварией не подтверждена."""
    r = client.get(f"/api/shifts/{shift}").json()
    s = next(x for x in r["stops"] if x["record_id"] == stop)
    assert s["ai"]["needs_clarification"]
    assert s["category"] == "unclassified"


def test_no_signal_reported_as_coverage(client):
    r = client.get("/api/shifts/S10").json()
    assert r["time"]["no_signal_minutes"] == 100
    assert r["time"]["coverage"] == pytest.approx(350 / 450)
    assert any("Связь" in w for w in r["warnings"])


def test_emulator_events_build_same_shift(client):
    from emulator.emulator import build_events
    events = build_events(config.DATA_DIRS[0], "S01", "S01-LIVE")
    types = [e["type"] for e in events]
    assert types[0] == "shift_start" and types[-1] == "shift_end"
    for ev in events:
        assert client.post("/api/events", json=ev).status_code == 200
    live = client.get("/api/shifts/S01-LIVE").json()
    assert live["oee"]["oee"] == pytest.approx(0.76)
    assert live["time"]["stop_minutes"] == 50
    assert {s["ai"]["category"] for s in live["stops"]} == {"breakdown", "material"}


def test_import_is_idempotent_and_keeps_decisions(client):
    client.post("/api/stops/S01-D0/decision", json={"category": "other"})
    files = [("files", (f"{t}.csv", (config.DATA_DIRS[0] / f"{t}.csv").read_bytes(), "text/csv"))
             for t in ("shifts", "states", "messages", "notes", "quality", "cycles", "planned_breaks")]
    res = client.post("/api/import", files=files, headers={"X-Role": "admin"}).json()
    assert res["errors"] == []
    r = client.get("/api/shifts/S01").json()
    assert next(s for s in r["stops"] if s["record_id"] == "S01-D0")["category"] == "other"
    assert r["output"]["cycles_count"] == 720


def test_roles(client):
    """Мастер решает по остановкам, но не загружает данные и не запускает эмулятор."""
    files = [("files", ("shifts.csv", (config.DATA_DIRS[0] / "shifts.csv").read_bytes(), "text/csv"))]
    assert client.post("/api/import", files=files).status_code == 403                       # по умолчанию - мастер
    assert client.post("/api/import", files=files, headers={"X-Role": "master"}).status_code == 403
    assert client.post("/api/emulator/start", json={"speed": 100}).status_code == 403
    assert client.post("/api/shifts/S01/reanalyze").status_code == 403
    assert client.post("/api/shifts/S01/reanalyze", headers={"X-Role": "admin"}).status_code == 200

    client.post("/api/stops/S01-D0/decision", json={"category": "other"})
    client.post("/api/stops/S01-D0/decision", json={"category": "breakdown"}, headers={"X-Role": "admin"})
    hist = client.get("/api/stops/S01-D0/decisions").json()
    assert [h["decided_by"] for h in hist] == ["администратор", "мастер"]


def test_import_excel_resaved_csv(client):
    """Русский Excel сохраняет CSV через «;» и в кодировке Windows-1251; имя файла может быть «notes (1).csv»."""
    text = ("machine_id;shift_id;record_id;start;end;comment\n"
            "TPA-01;S01;S01-N9;2026-11-01T14:01:00+05:00;2026-11-01T14:19:00+05:00;Ждали гранулу со склада\n")
    files = [("files", ("notes (1).csv", text.encode("cp1251"), "text/csv"))]
    res = client.post("/api/import", files=files, headers={"X-Role": "admin"})
    assert res.status_code == 200
    assert res.json()["errors"] == [] and res.json()["rows"] == {"notes": 1}
    stop = next(s for s in client.get("/api/shifts/S01").json()["stops"] if s["start"].endswith("14:00:00+05:00"))
    assert "S01-N9" in [n["record_id"] for n in stop["notes"]]
    assert next(n for n in stop["notes"] if n["record_id"] == "S01-N9")["comment"] == "Ждали гранулу со склада"


def test_import_error_report_is_short(client):
    bad = "machine_id,shift_id,cycle_no,end,duration_s,produced\n" + \
          "".join(f"TPA-01,S01,{9000 + i},не дата,30,2\n" for i in range(40))
    res = client.post("/api/import", files=[("files", ("cycles.csv", bad.encode(), "text/csv"))],
                      headers={"X-Role": "admin"}).json()
    assert len(res["errors"]) == 6 and "ещё 35" in res["errors"][-1]


def test_events_token(client, monkeypatch):
    """С заданным ключом шлюза посторонний не может прислать «событие станка»."""
    monkeypatch.setattr(config, "EVENTS_TOKEN", "secret")
    ev = {"type": "message", "machine_id": "TPA-01", "shift_id": "S01", "time": "2026-11-01T10:00:00+05:00",
          "record_id": "X1", "message": "тест"}
    assert client.post("/api/events", json=ev).status_code == 401
    assert client.post("/api/events", json=ev, headers={"X-Events-Token": "secret"}).status_code == 200


def test_ai_on_unseen_phrases():
    """ИИ на 40 новых фразах, которых нет в обучении (ml/holdout.csv): не ниже 85 %."""
    from app.classifier import get_model, load_training_data
    from ml.train import HOLDOUT_PATH, holdout_accuracy
    train_texts = {t.lower() for t in load_training_data()[0]}
    assert not train_texts & {t.lower() for t in load_training_data(HOLDOUT_PATH)[0]}, "фразы утекли в обучение"
    acc, _ = holdout_accuracy(get_model())
    assert acc >= 0.85


def test_daily_summary(client):
    r = client.get("/api/days").json()
    assert [d["date"] for d in r["days"]] == ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05"]
    first = r["days"][0]
    assert {s["shift_id"] for s in first["shifts"]} == {"S01", "S02"}
    assert first["shortfall"] == 132 + 115            # недовыпуски смен складываются
    s01 = next(s for s in first["shifts"] if s["shift_id"] == "S01")
    assert s01["oee"] == pytest.approx(0.76)
    assert r["days"][-1]["incomplete_data"]            # S10 теряла связь

    only = client.get("/api/days?machine_id=TPA-01").json()
    assert all(s["machine_id"] == "TPA-01" for d in only["days"] for s in d["shifts"])
    assert only["days"][0]["oee"] == pytest.approx(0.76)   # день из одной смены = OEE смены


def test_shift_without_output_data_and_impossible_speed(client):
    """Неполные данные: нет ни циклов, ни сводки ОТК - выпуск неизвестен, а не «медленная работа».
    Выпуск выше идеального - предупреждение о данных вместо молчаливых 110 %."""
    A = {"X-Role": "admin"}
    shifts = ("machine_id,shift_id,product,start,end,planned_seconds,ideal_cycle_s,active_cavities,target_good\n"
              "TPA-09,Z1,Корпус,2026-12-01T07:30:00+05:00,2026-12-01T09:30:00+05:00,7200,30,2,400\n"
              "TPA-09,Z2,Корпус,2026-12-01T10:00:00+05:00,2026-12-01T11:00:00+05:00,3600,30,2,200\n")
    states = ("machine_id,shift_id,record_id,start,end,state\n"
              "TPA-09,Z1,Z1-R0,2026-12-01T07:30:00+05:00,2026-12-01T09:00:00+05:00,RUN\n"
              "TPA-09,Z1,Z1-D0,2026-12-01T09:00:00+05:00,2026-12-01T09:30:00+05:00,STOP\n"
              "TPA-09,Z2,Z2-R0,2026-12-01T10:00:00+05:00,2026-12-01T11:00:00+05:00,RUN\n")
    quality = "machine_id,shift_id,scope,produced,rejected\nTPA-09,Z2,whole_shift,264,4\n"   # максимум - 240
    r = client.post("/api/import", headers=A, files=[("files", ("shifts.csv", shifts.encode(), "text/csv")),
                                                     ("files", ("states.csv", states.encode(), "text/csv")),
                                                     ("files", ("quality.csv", quality.encode(), "text/csv"))]).json()
    assert r["errors"] == []

    z1 = client.get("/api/shifts/Z1").json()
    assert z1["output"]["no_output_data"] and z1["oee"]["performance"] is None and z1["oee"]["oee"] is None
    assert z1["losses_pieces"]["speed"] == 0 and z1["whatif"] is None
    assert any("Нет данных о выпуске" in w for w in z1["warnings"])
    assert client.get("/api/shifts/Z1/export.xlsx").status_code == 200

    z2 = client.get("/api/shifts/Z2").json()
    assert z2["oee"]["performance"] == pytest.approx(1.1)
    assert any("Производительность 110%" in w for w in z2["warnings"])


def test_note_covering_two_stops_shown_at_both(client):
    """Заметка, перекрывающая две остановки, видна у обеих. Основная - где пересечение больше;
    у остановки без своей заметки ИИ берёт эту заметку, а не остаётся вовсе без слов мастера."""
    A = {"X-Role": "admin"}
    shifts = ("machine_id,shift_id,product,start,end,planned_seconds,ideal_cycle_s,active_cavities,target_good\n"
              "TPA-09,Z3,Корпус,2026-12-02T08:00:00+05:00,2026-12-02T10:00:00+05:00,7200,30,2,400\n")
    states = ("machine_id,shift_id,record_id,start,end,state\n"
              "TPA-09,Z3,Z3-R0,2026-12-02T08:00:00+05:00,2026-12-02T09:00:00+05:00,RUN\n"
              "TPA-09,Z3,Z3-D0,2026-12-02T09:00:00+05:00,2026-12-02T09:10:00+05:00,STOP\n"
              "TPA-09,Z3,Z3-R1,2026-12-02T09:10:00+05:00,2026-12-02T09:20:00+05:00,RUN\n"
              "TPA-09,Z3,Z3-D1,2026-12-02T09:20:00+05:00,2026-12-02T09:40:00+05:00,STOP\n"
              "TPA-09,Z3,Z3-R2,2026-12-02T09:40:00+05:00,2026-12-02T10:00:00+05:00,RUN\n")
    notes = ("machine_id,shift_id,record_id,start,end,comment\n"
             "TPA-09,Z3,Z3-N0,2026-12-02T09:05:00+05:00,2026-12-02T09:35:00+05:00,\"Ждали гранулу, бункер пустой\"\n")
    r = client.post("/api/import", headers=A, files=[("files", ("shifts.csv", shifts.encode(), "text/csv")),
                                                     ("files", ("states.csv", states.encode(), "text/csv")),
                                                     ("files", ("notes.csv", notes.encode(), "text/csv"))]).json()
    assert r["errors"] == []
    stops = {s["record_id"]: s for s in client.get("/api/shifts/Z3").json()["stops"]}
    d0, d1 = stops["Z3-D0"], stops["Z3-D1"]
    assert [n["record_id"] for n in d0["notes"]] == [n["record_id"] for n in d1["notes"]] == ["Z3-N0"]
    assert d1["notes"][0]["primary"] and not d0["notes"][0]["primary"] and d0["notes"][0]["shared"]
    assert d0["ai"]["category"] == d1["ai"]["category"] == "material"     # обе остановки - ожидание сырья


def test_other_design_same_page(client):
    """Другой дизайн: /dark и /light - та же страница с файлом темы поверх основного оформления."""
    main = client.get("/").text
    for theme in ("dark", "light"):
        html = client.get(f"/{theme}").text
        assert f'/static/themes/{theme}.css' in html and f'class="theme-{theme}"' in html
        assert html.count('id="') == main.count('id="')                  # разметка та же
        assert client.get(f"/static/themes/{theme}.css").status_code == 200
    assert client.get("/nope").status_code == 404


def test_recurrence_counts_same_cause_across_machine_shifts(client):
    """Повторяемость считается по всем сменам того же станка и только по причинам этой смены."""
    r = client.get("/api/shifts/S01").json()
    rec = {x["category"]: x for x in r["recurrence"]}
    present = {s["category"] for s in r["stops"]} - {"unclassified"}
    assert set(rec) <= present
    machine_shifts = {s["shift_id"] for s in client.get("/api/shifts").json() if s["machine_id"] == "TPA-01"}
    for x in rec.values():
        assert "S01" in x["shifts"] and set(x["shifts"]) <= machine_shifts
        assert x["total_shifts"] == len(machine_shifts)
        assert x["repeats"] == (x["shift_count"] >= 2)
        assert (x["action"] is not None) == x["repeats"]


def test_recurrence_follows_master_decision(client):
    """Мастер переносит остановку в «иное» - она уходит из повторяемости поломок."""
    before = {x["category"]: x for x in client.get("/api/shifts/S01").json()["recurrence"]}
    stop = next(s for s in client.get("/api/shifts/S01").json()["stops"] if s["category"] == "breakdown")
    r = client.post(f"/api/stops/{stop['record_id']}/decision", json={"category": "other"}).json()
    after = {x["category"]: x for x in r["recurrence"]}
    assert "other" in after
    if "breakdown" in after:
        assert after["breakdown"]["stops"] == before["breakdown"]["stops"] - 1
