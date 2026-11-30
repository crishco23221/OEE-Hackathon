"""«Что, если»: модель без изменений даёт факт, пути к плану действительно выполняют план."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import config
from app.whatif import simulate


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.sqlite3")
    from app.main import app
    with TestClient(app) as c:
        yield c


def test_s01_model_matches_fact_and_maximum(client):
    w = client.get("/api/shifts/S01").json()["whatif"]
    now = simulate(w["base"])
    assert now["good"] == pytest.approx(1368)          # без изменений - ровно факт
    assert now["oee"] == pytest.approx(0.76)
    assert w["best_good"] == pytest.approx(1800)        # без всех потерь - теоретический максимум
    assert {lv["label"] for lv in w["levers"]} == {"Поломка", "Ожидание сырья", "Медленные циклы", "Брак"}


def test_s01_routes_to_plan(client):
    w = client.get("/api/shifts/S01").json()["whatif"]
    routes = {r["title"]: r for r in w["routes"]}
    stops = routes["Убрать простои"]["steps"]
    # поломку целиком (30 мин) и 9 мин ожидания сырья: 1 368 + 102,6 + 30,8 ≥ 1 500
    assert stops == [{"id": "stop:breakdown", "amount": 30.0}, {"id": "stop:material", "amount": 9.0}]
    assert routes["Ускорить циклы и снизить брак"]["steps"] == [{"id": "speed", "amount": 90.0}]
    for r in w["routes"]:
        assert r["good"] >= 1500


def test_whatif_when_plan_met_or_unreachable(client):
    s04 = client.get("/api/shifts/S04").json()["whatif"]
    assert s04["current_good"] >= s04["target"] and s04["routes"] == []
    s10 = client.get("/api/shifts/S10").json()["whatif"]
    # 100 минут без связи - даже без всех потерь план 3 650 недостижим
    assert not s10["reachable"] and s10["best_good"] == pytest.approx(3500) and s10["routes"] == []
