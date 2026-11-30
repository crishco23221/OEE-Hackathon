"""HTTP API и веб-интерфейс мастера.

    uvicorn app.main:app --port 8000
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, db, recurrence
from .analysis import analyze_shift
from .classifier import get_model
from .export import period_workbook, shift_workbook
from .importer import ORDER, decode_csv, import_directory, import_tables
from .live import broker, ingest, sse_format
from .oee import compute
from .reports import daily_summary
from .repository import list_shifts, load_shift
from .timeutil import parse_ts

STATIC = Path(__file__).parent / "static"
# Одно соединение SQLite на процесс: обращения из потоков пула сериализуем.
# Для прототипа этого достаточно; при переходе на PostgreSQL - пул соединений.
_lock = threading.RLock()


def bootstrap(conn: sqlite3.Connection) -> None:
    """Создаёт схему, загружает выданные CSV при пустой базе и прогоняет ИИ по остановкам."""
    db.init_db(conn)
    get_model()
    if conn.execute("SELECT COUNT(*) FROM shifts").fetchone()[0] == 0:
        for d in config.DATA_DIRS:
            if d.exists():
                import_directory(conn, d)
    for s in list_shifts(conn):
        analyze_shift(conn, s["shift_id"])


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.conn = db.connect()
    bootstrap(app.state.conn)
    yield
    app.state.conn.close()


app = FastAPI(title="KDR OEE - разбор смены ТПА", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def _conn(request: Request) -> sqlite3.Connection:
    return request.app.state.conn


# --- Роли. Интерфейс передаёт выбранную роль в заголовке X-Role (переключатель в шапке страницы).
#   master - смотрит смены и дни, подтверждает или исправляет причины остановок;
#   admin  - всё то же плюс загрузка CSV, запуск эмулятора и повторный анализ ИИ.
# Роль администратора закрыта паролем (OEE_ADMIN_PASSWORD): после входа (POST /api/login) браузер
# получает ключ и шлёт его в заголовке X-Admin-Token. Без верного ключа запрос считается запросом мастера,
# поэтому подставить «X-Role: admin» вручную не получится. В пилоте - вход через учётную запись завода.
ROLES = {"master": "мастер", "admin": "администратор"}


def _admin_token() -> str:
    """Ключ администратора: подпись HMAC от пароля. Пароль в браузере не хранится, ключ не меняется
    при перезапуске сервера и перестаёт действовать, как только пароль сменили."""
    return hmac.new(config.ADMIN_PASSWORD.encode(), b"oee-admin-role", hashlib.sha256).hexdigest()


def _role(request: Request) -> str:
    role = request.headers.get("X-Role", "master")
    if role == "admin" and config.ADMIN_PASSWORD:
        token = request.headers.get("X-Admin-Token", "")
        if not hmac.compare_digest(token.encode(), _admin_token().encode()):
            return "master"
    return role if role in ROLES else "master"


def _require_admin(request: Request) -> None:
    if _role(request) != "admin":
        raise HTTPException(403, "Доступно только администратору: выберите роль «Администратор» и введите пароль")


class Login(BaseModel):
    password: str = Field(max_length=200)


@app.post("/api/login")
def login(body: Login) -> dict:
    """Вход администратора: верный пароль → ключ для заголовка X-Admin-Token."""
    if not config.ADMIN_PASSWORD:
        return {"token": ""}
    if not hmac.compare_digest(body.password.encode(), config.ADMIN_PASSWORD.encode()):
        time.sleep(1)               # замедляем перебор паролей
        raise HTTPException(401, "Неверный пароль")
    return {"token": _admin_token()}


@app.get("/api/settings")
def settings(request: Request) -> dict:
    """Что нужно интерфейсу при загрузке: действующая роль, нужен ли пароль, цена изделия."""
    return {"role": _role(request), "admin_password": bool(config.ADMIN_PASSWORD),
            "piece_price_kzt": config.PIECE_PRICE_KZT, "demo": config.DEMO_MODE,
            # демо-пароль показываем только в демо-режиме: на заводе он не уходит в браузер
            "demo_password": config.ADMIN_PASSWORD if config.DEMO_MODE else ""}


@app.post("/api/demo/reset")
def demo_reset(request: Request) -> dict:
    """Возвращает демо к исходным данным: стирает всё и заново загружает выданные CSV.

    Только в демо-режиме (на заводе - 404): журнал решений мастера в работе не удаляется.
    Доступно любой роли, чтобы проверяющий мог начать сценарий с чистого листа."""
    if not config.DEMO_MODE:
        raise HTTPException(404, "Сброс доступен только в демо-режиме")
    if _emulator_thread and _emulator_thread.is_alive():
        raise HTTPException(409, "Идёт эмулятор - дождитесь конца смены и повторите")
    conn = _conn(request)
    with _lock:
        with conn:
            for table in db.TABLES:
                conn.execute(f"DELETE FROM {table}")   # имена таблиц - константы из app/db.py
        bootstrap(conn)
        count = conn.execute("SELECT COUNT(*) FROM shifts").fetchone()[0]
    broker.publish({"reset": True})
    return {"ok": True, "shifts": count}


def _as_of(conn: sqlite3.Connection, shift_id: str) -> datetime | None:
    """Для живой смены - время последнего полученного события."""
    open_state = conn.execute("SELECT 1 FROM states WHERE shift_id=? AND end IS NULL", (shift_id,)).fetchone()
    if not open_state:
        return None
    row = conn.execute(
        """SELECT MAX(t) FROM (SELECT MAX(start) t FROM states WHERE shift_id=:s
                              UNION ALL SELECT MAX(end) FROM cycles WHERE shift_id=:s
                              UNION ALL SELECT MAX(time) FROM messages WHERE shift_id=:s)""",
        {"s": shift_id}).fetchone()
    return parse_ts(row[0]) if row and row[0] else None


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


# --- Тот же сайт в другом дизайне: та же страница, те же данные и логика, поверх основного
# оформления подключается файл темы из static/themes/. /dark - «пульт диспетчера» (тёмный),
# /light - «лист бумаги» (светлый). Ссылки «на главную» ведут на главную этой же темы.
THEMES = ("dark", "light")
THEME_FONTS = ('<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700'
               '&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">')


@app.get("/{theme}", include_in_schema=False)
def themed_index(theme: str) -> HTMLResponse:
    if theme not in THEMES:
        raise HTTPException(404, "Страница не найдена")
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    html = re.sub(r'(<link rel="stylesheet" href="/static/style\.css[^"]*">)',
                  lambda m: f'{THEME_FONTS}\n  {m[1]}\n  <link rel="stylesheet" href="/static/themes/{theme}.css?v=2">',
                  html, count=1)
    html = html.replace("<body>", f'<body class="theme-{theme}">', 1).replace('href="/"', f'href="/{theme}"')
    return HTMLResponse(html)


@app.get("/api/health")
def health(request: Request) -> dict:
    return {"ok": True, "model": get_model().version,
            "shifts": _conn(request).execute("SELECT COUNT(*) FROM shifts").fetchone()[0]}


@app.get("/api/categories")
def categories() -> dict:
    return config.CATEGORIES


@app.get("/api/shifts")
def shifts(request: Request) -> list[dict]:
    with _lock:
        return list_shifts(_conn(request))


@app.get("/api/shifts/{shift_id}")
def shift_report(shift_id: str, request: Request) -> dict:
    conn = _conn(request)
    with _lock:
        data = load_shift(conn, shift_id)
        as_of = _as_of(conn, shift_id) if data else None
        if data is None:
            raise HTTPException(404, f"Смена {shift_id} не найдена")
        rep = compute(data, as_of=as_of)
        # Та же причина в других сменах станка (app/recurrence.py)
        rep["recurrence"] = recurrence.for_shift(conn, rep)
    return rep


@app.get("/api/days")
def days(request: Request, machine_id: str | None = None) -> dict:
    """Сводка по дням: OEE, план/факт, простой по причинам; внутри - смены дня."""
    with _lock:
        return daily_summary(_conn(request), machine_id or None)


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _xlsx(body: bytes, filename: str) -> Response:
    return Response(body, media_type=XLSX, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/shifts/{shift_id}/export.xlsx")
def shift_export(shift_id: str, request: Request,
                 price_kzt: float | None = Query(None, gt=0, le=1e9)) -> Response:
    """Отчёт смены в Excel: итоги с формулами OEE, потери в изделиях и тенге, остановки, медленные циклы."""
    rep = shift_report(shift_id, request)
    return _xlsx(shift_workbook(rep, price_kzt or config.PIECE_PRICE_KZT), f"oee_{re.sub(r'[^A-Za-z0-9_-]', '_', shift_id)}.xlsx")


@app.get("/api/export.xlsx")
def period_export(request: Request, machine_id: str | None = None) -> Response:
    """Сводка за весь период в Excel: по дням, по сменам и все остановки."""
    summary = days(request, machine_id)
    ids = [s["shift_id"] for d in summary["days"] for s in d["shifts"]]
    reports = [shift_report(sid, request) for sid in ids]
    suffix = "_" + re.sub(r"[^A-Za-z0-9_-]", "_", machine_id) if machine_id else ""
    return _xlsx(period_workbook(summary, reports), f"oee_period{suffix}.xlsx")


class Decision(BaseModel):
    category: str
    comment: str | None = Field(default=None, max_length=500)


@app.post("/api/stops/{record_id}/decision")
def decide(record_id: str, body: Decision, request: Request) -> dict:
    if body.category not in config.CATEGORIES:
        raise HTTPException(422, f"Категория должна быть одной из: {', '.join(config.CATEGORIES)}")
    conn = _conn(request)
    stop = conn.execute("SELECT shift_id, state FROM states WHERE record_id=?", (record_id,)).fetchone()
    if stop is None or stop["state"] != "STOP":
        raise HTTPException(404, "Остановка не найдена")
    with _lock, conn:
        conn.execute("INSERT INTO stop_decisions (stop_record_id, shift_id, category, decided_by, comment, decided_at) "
                     "VALUES (?, ?, ?, ?, ?, ?)",
                     (record_id, stop["shift_id"], body.category, ROLES[_role(request)], body.comment,
                      datetime.now(timezone.utc).isoformat(timespec="seconds")))
    broker.publish({"decision": {"shift_id": stop["shift_id"], "record_id": record_id}})
    return shift_report(stop["shift_id"], request)


@app.get("/api/stops/{record_id}/decisions")
def decision_history(record_id: str, request: Request) -> list[dict]:
    with _lock:
        rows = _conn(request).execute("SELECT * FROM stop_decisions WHERE stop_record_id=? ORDER BY id DESC",
                                      (record_id,)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/shifts/{shift_id}/reanalyze")
def reanalyze(shift_id: str, request: Request) -> dict:
    _require_admin(request)
    with _lock:
        n = analyze_shift(_conn(request), shift_id, force=True)
    return {"analyzed": n}


@app.post("/api/import")
async def import_csv(request: Request, files: list[UploadFile] = File(...)) -> dict:
    """Загрузка выгрузок цеха: любые из shifts/states/messages/notes/quality/cycles/planned_breaks.csv."""
    _require_admin(request)
    sources, skipped = {}, []
    for f in files:
        # «States.csv», «states (1).csv», «states - копия.csv» → states
        name = re.split(r"[\s(]", Path(f.filename or "").stem.strip().lower(), maxsplit=1)[0]
        if name in ORDER:
            sources[name] = decode_csv(await f.read())
        else:
            skipped.append(f.filename)
    conn = _conn(request)
    with _lock:
        report = import_tables(conn, sources)
        for sid in report.shift_ids:
            analyze_shift(conn, sid)
    return {"rows": report.rows, "errors": report.errors, "skipped": skipped,
            "shifts": sorted(report.shift_ids)}


@app.post("/api/events")
async def post_event(request: Request) -> dict:
    if config.EVENTS_TOKEN and request.headers.get("X-Events-Token") != config.EVENTS_TOKEN:
        raise HTTPException(401, "Нужен ключ шлюза станка в заголовке X-Events-Token")
    ev = await request.json()
    try:
        with _lock:
            return ingest(_conn(request), ev)
    except (ValueError, KeyError, sqlite3.IntegrityError) as exc:
        raise HTTPException(422, str(exc))


class EmulatorRun(BaseModel):
    source_shift: str = "S01"
    speed: float = Field(default=120, ge=1, le=5000)


_emulator_thread: threading.Thread | None = None


@app.post("/api/emulator/start")
def start_emulator(body: EmulatorRun, request: Request) -> dict:
    """Запускает эмулятор ТПА в фоне: он шлёт события в этот же сервер через POST /api/events."""
    global _emulator_thread
    from emulator.emulator import build_events, run

    _require_admin(request)
    if _emulator_thread and _emulator_thread.is_alive():
        raise HTTPException(409, "Эмулятор уже работает - дождитесь конца смены")
    def has_shift(d: Path) -> bool:
        f = d / "shifts.csv"
        return f.exists() and any(row.get("shift_id") == body.source_shift
                                  for row in csv.DictReader(decode_csv(f.read_bytes()).splitlines()))

    data_dir = next((d for d in config.DATA_DIRS if has_shift(d)), None)
    if data_dir is None:
        raise HTTPException(404, f"Нет CSV для смены {body.source_shift}")
    live_id = f"{body.source_shift}-LIVE"
    events = build_events(data_dir, body.source_shift, live_id)
    # Шлём события напрямую в этот процесс, а не через внешний адрес:
    # на хостинге внешний адрес идёт через прокси (https), а локальный порт - всегда доступен.
    port = request.scope.get("server", (None, 8000))[1]
    base_url = f"http://127.0.0.1:{port}"
    _emulator_thread = threading.Thread(target=run, args=(base_url, events, body.speed, True, config.EVENTS_TOKEN),
                                        daemon=True)
    _emulator_thread.start()
    return {"shift_id": live_id, "events": len(events), "speed": body.speed}


@app.get("/api/stream")
async def stream(request: Request) -> StreamingResponse:
    q = broker.subscribe()

    async def gen():
        try:
            yield sse_format({"hello": True})
            while not await request.is_disconnected():
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=15)
                    yield sse_format(payload)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            broker.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
