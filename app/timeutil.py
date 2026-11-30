"""Работа со временем. Все метки - ISO 8601 с явным смещением (+05:00)."""
from __future__ import annotations

from datetime import datetime


def parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError(f"нет смещения часового пояса: {value}")
    return dt


def seconds_between(start: str | datetime, end: str | datetime) -> float:
    s = parse_ts(start) if isinstance(start, str) else start
    e = parse_ts(end) if isinstance(end, str) else end
    return (e - s).total_seconds()


def overlap_seconds(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> float:
    """Пересечение полуинтервалов [a_start, a_end) и [b_start, b_end) в секундах."""
    return max(0.0, (min(a_end, b_end) - max(a_start, b_start)).total_seconds())
