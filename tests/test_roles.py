"""Роль администратора под паролем: без верного ключа заголовок «X-Role: admin» ничего не даёт."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import config

PASSWORD = "test-password"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.sqlite3")
    monkeypatch.setattr(config, "ADMIN_PASSWORD", PASSWORD)
    from app import main
    monkeypatch.setattr(main.time, "sleep", lambda s: None)    # не ждём секунду на неверном пароле
    with TestClient(main.app) as c:
        yield c


def test_admin_requires_password(client):
    admin = {"X-Role": "admin"}
    # подставить роль вручную нельзя: сервер считает такой запрос запросом мастера
    assert client.get("/api/settings", headers=admin).json() == {
        "role": "master", "admin_password": True, "piece_price_kzt": config.PIECE_PRICE_KZT}
    assert client.post("/api/shifts/S01/reanalyze", headers=admin).status_code == 403
    assert client.post("/api/shifts/S01/reanalyze", headers={**admin, "X-Admin-Token": "fake-token"}).status_code == 403

    assert client.post("/api/login", json={"password": "12345-wrong"}).status_code == 401
    token = client.post("/api/login", json={"password": PASSWORD}).json()["token"]
    assert PASSWORD not in token
    with_token = {**admin, "X-Admin-Token": token}
    assert client.get("/api/settings", headers=with_token).json()["role"] == "admin"
    assert client.post("/api/shifts/S01/reanalyze", headers=with_token).status_code == 200


def test_master_needs_no_password(client):
    r = client.post("/api/stops/S01-D0/decision", json={"category": "changeover"})
    assert r.status_code == 200
    hist = client.get("/api/stops/S01-D0/decisions").json()
    assert hist[0]["decided_by"] == "мастер"


def test_without_password_admin_is_open(client, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "")      # локальный запуск без OEE_ADMIN_PASSWORD
    assert client.get("/api/settings", headers={"X-Role": "admin"}).json()["role"] == "admin"
    assert client.post("/api/login", json={"password": ""}).json() == {"token": ""}
