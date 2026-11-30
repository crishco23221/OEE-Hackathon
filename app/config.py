"""Настройки приложения. Всё переопределяется переменными окружения (или файлом .env)."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """Минимальная загрузка .env без внешних зависимостей. Реальные переменные окружения важнее."""
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"'))


_load_dotenv()

DB_PATH = Path(os.environ.get("OEE_DB_PATH", ROOT / "oee.sqlite3"))
DATA_DIRS = [Path(p) for p in os.environ.get(
    "OEE_DATA_DIRS", f"{ROOT / 'data' / 'basic' / 'S01'};{ROOT / 'data' / 'advanced'}"
).split(";") if p]
MODEL_PATH = Path(os.environ.get("OEE_MODEL_PATH", ROOT / "ml" / "stop_reason_model.joblib"))
TRAIN_DATA_PATH = ROOT / "ml" / "train_data.csv"

# Порог уверенности, ниже которого источник считается «неинформативным».
MIN_CONFIDENCE = float(os.environ.get("OEE_MIN_CONFIDENCE", "0.45"))
# Цикл считается замедленным, если он дольше идеального на этот коэффициент.
SLOW_CYCLE_FACTOR = float(os.environ.get("OEE_SLOW_CYCLE_FACTOR", "1.05"))

# Ключ шлюза станка. Если задан, POST /api/events принимает события только с заголовком
# X-Events-Token: <ключ>. На публичном сайте он не даёт посторонним присылать «события станка».
# Встроенный эмулятор подставляет ключ сам. Пусто - проверка выключена (локальный запуск).
EVENTS_TOKEN = os.environ.get("OEE_EVENTS_TOKEN", "")

# Пароль роли «Администратор» (загрузка CSV, эмулятор, повторный анализ ИИ). Задаётся только
# переменной окружения, в коде его нет. Пусто - роль открыта без пароля (локальный запуск).
ADMIN_PASSWORD = os.environ.get("OEE_ADMIN_PASSWORD", "")

# Демо-режим для проверки прототипа: окно входа показывает пароль администратора, а в шапке есть
# кнопка «Сбросить демо» - она стирает решения мастера, живые смены и загруженные файлы и заново
# загружает выданные CSV. На заводе выключается: OEE_DEMO_MODE=0 (журнал решений только дописывается).
DEMO_MODE = os.environ.get("OEE_DEMO_MODE", "1") == "1"

# Цена одного годного изделия, тенге: по ней потери в изделиях переводятся в деньги.
# Условное значение по умолчанию; на экране его можно поменять, в пилоте - цена из учётной системы.
PIECE_PRICE_KZT = float(os.environ.get("OEE_PIECE_PRICE_KZT", "300"))

CATEGORIES = {
    "breakdown": "Поломка",
    "changeover": "Переналадка",
    "material": "Ожидание сырья",
    "other": "Иное",
}
