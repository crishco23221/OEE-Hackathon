"""Выгрузка в Excel: формулы в файле дают те же числа, что и сервер."""
from __future__ import annotations

import io
import re

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import config


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.sqlite3")
    from app.main import app
    with TestClient(app) as c:
        yield c


def evaluate(ws, ref: str):
    """Мини-вычислитель формул Excel: хватает для IF/OR/MAX/SUM и арифметики, которые мы пишем в отчёт.
    Excel и LibreOffice при открытии считают то же самое (в файле стоит fullCalcOnLoad)."""
    value = ws[ref].value
    if not (isinstance(value, str) and value.startswith("=")):
        return value
    expr = value[1:]
    expr = re.sub(r"SUM\(([A-Z]+)(\d+):([A-Z]+)(\d+)\)",
                  lambda m: "(" + "+".join(f"{m[1]}{r}" for r in range(int(m[2]), int(m[4]) + 1)) + ")", expr)
    expr = re.sub(r"'([^']+)'!\$?([A-Z]+)\$?(\d+)", lambda m: f"_s('{m[1]}','{m[2]}{m[3]}')", expr)
    expr = expr.replace("$", "").replace("<>", "!=")
    expr = re.sub(r"(?<![<>!=])=(?!=)", "==", expr)
    expr = expr.replace("IF(", "_if(").replace("OR(", "_or(").replace("MAX(", "max(")
    expr = re.sub(r"(?<!')\b([A-Z]+\d+)\b(?!')", lambda m: f"_v('{m[1]}')", expr)
    return eval(expr, {"_if": lambda c, a, b: a if c else b, "_or": lambda *a: any(a), "max": max,
                       "_v": lambda r: evaluate(ws, r), "_s": lambda sh, r: evaluate(ws.parent[sh], r)})


def test_shift_export_formulas_match_server(client):
    rep = client.get("/api/shifts/S01").json()
    r = client.get("/api/shifts/S01/export.xlsx")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert 'filename="oee_S01.xlsx"' in r.headers["content-disposition"]
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ["Итоги", "Потери", "Остановки", "Медленные циклы"]

    ws = wb["Итоги"]
    by_name = {ws.cell(row=i, column=1).value: f"B{i}" for i in range(5, 22)}
    assert evaluate(ws, by_name["Годные, шт"]) == 1368
    assert evaluate(ws, by_name["Недовыпуск, шт"]) == 132
    k = rep["oee"]
    assert evaluate(ws, by_name["Доступность"]) == pytest.approx(k["availability"])
    assert evaluate(ws, by_name["Производительность"]) == pytest.approx(k["performance"])
    assert evaluate(ws, by_name["Качество"]) == pytest.approx(k["quality"])
    assert evaluate(ws, by_name["OEE"]) == pytest.approx(0.76)
    assert evaluate(ws, by_name["Цена изделия, ₸"]) == config.PIECE_PRICE_KZT
    assert evaluate(ws, by_name["Недовыпуск, ₸"]) == pytest.approx(132 * config.PIECE_PRICE_KZT)

    ws = wb["Потери"]
    total_row = next(i for i in range(4, 20) if ws.cell(row=i, column=1).value.startswith("Итого"))
    assert evaluate(ws, f"B{total_row}") == pytest.approx(1800)       # теоретический максимум S01
    assert evaluate(ws, "D4") == pytest.approx(1368 / 1800)           # доля годных
    assert evaluate(ws, "C5") == pytest.approx(72 * config.PIECE_PRICE_KZT)   # брак в тенге
    assert evaluate(ws, f"C{total_row}") == pytest.approx(1800 * config.PIECE_PRICE_KZT)

    # цену можно передать из интерфейса: ?price_kzt=450
    ws = load_workbook(io.BytesIO(client.get("/api/shifts/S01/export.xlsx?price_kzt=450").content))["Итоги"]
    assert evaluate(ws, "B20") == 450 and evaluate(ws, "B21") == 132 * 450
    assert client.get("/api/shifts/S01/export.xlsx?price_kzt=-1").status_code == 422

    ws = wb["Остановки"]
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    assert [(row[0], row[3], row[4], row[9], row[10]) for row in rows] == [
        ("S01-D0", 30, 120, "Поломка", "ИИ"), ("S01-D2", 20, 80, "Ожидание сырья", "ИИ")]


def test_shift_export_shows_master_decision_and_pending(client):
    client.post("/api/stops/S01-D0/decision", json={"category": "changeover", "comment": "смена формы"})
    ws = load_workbook(io.BytesIO(client.get("/api/shifts/S01/export.xlsx").content))["Остановки"]
    row = next(r for r in ws.iter_rows(min_row=2, values_only=True) if r[0] == "S01-D0")
    assert (row[9], row[10], row[11]) == ("Переналадка", "Мастер", "смена формы")

    ws = load_workbook(io.BytesIO(client.get("/api/shifts/S04/export.xlsx").content))["Остановки"]
    row = next(r for r in ws.iter_rows(min_row=2, values_only=True) if r[0] == "S04-D2")
    assert (row[9], row[10]) == ("Требует уточнения", "Ждёт решения мастера")
    assert "гидронасоса" in row[5] and "материала" in row[6]


def test_period_export(client):
    days = client.get("/api/days").json()["days"]
    wb = load_workbook(io.BytesIO(client.get("/api/export.xlsx").content))
    assert wb.sheetnames == ["По дням", "Смены", "Остановки"]
    assert wb["По дням"].max_row - 1 == len(days) == 5
    assert wb["Смены"].max_row - 1 == sum(len(d["shifts"]) for d in days)
    first = next(wb["Смены"].iter_rows(min_row=2, values_only=True))
    assert first[0] == "S01" and first[4] == pytest.approx(0.76)
    n_stops = sum(d["shifts"][i]["stops"] for d in days for i in range(len(d["shifts"])))
    assert wb["Остановки"].max_row - 1 == n_stops
    # фильтр по станку: только TPA-02
    wb = load_workbook(io.BytesIO(client.get("/api/export.xlsx?machine_id=TPA-02").content))
    assert {r[1] for r in wb["Смены"].iter_rows(min_row=2, values_only=True)} == {"TPA-02"}
    assert client.get("/api/shifts/NOPE/export.xlsx").status_code == 404
