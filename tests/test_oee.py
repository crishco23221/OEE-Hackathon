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
    assert client.post("/api/import", files=files).status_code == 403                       # по умолчанию — мастер
    assert client.post("/api/import", files=files, headers={"X-Role": "master"}).status_code == 403
    assert client.post("/api/emulator/start", json={"speed": 100}).status_code == 403
    assert client.post("/api/shifts/S01/reanalyze").status_code == 403
    assert client.post("/api/shifts/S01/reanalyze", headers={"X-Role": "admin"}).status_code == 200

    client.post("/api/stops/S01-D0/decision", json={"category": "other"})
    client.post("/api/stops/S01-D0/decision", json={"category": "breakdown"}, headers={"X-Role": "admin"})
    hist = client.get("/api/stops/S01-D0/decisions").json()
    assert [h["decided_by"] for h in hist] == ["администратор", "мастер"]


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
