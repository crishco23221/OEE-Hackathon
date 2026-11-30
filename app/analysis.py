"""Определение вероятной причины остановки по двум источникам и сохранение вывода.

Логика сведения:
  1. Каждый текст (сообщение станка, заметка мастера) классифицируется отдельно.
  2. Источник считается информативным, если модель уверена (≥ MIN_CONFIDENCE) и класс ≠ none.
  3. Оба информативны и совпадают          → причина подтверждена двумя источниками.
     Оба информативны и расходятся         → противоречие: предлагаем уточнить.
                                              Подсказка - по заметке (она уточняет причину),
                                              альтернатива - по сообщению станка.
     Информативен один                     → причина по нему, уверенность ниже.
     Ни один                               → «иное», требуется уточнение мастером.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from . import config
from .classifier import LABELS_RU, get_model
from .matching import match_stops, notes_for_ai
from .repository import load_shift


def _informative(pred: dict) -> bool:
    return pred["label"] != "none" and pred["confidence"] >= config.MIN_CONFIDENCE


def _quote(text: str) -> str:
    return f"«{text}»"


def analyze_stop(messages: list[dict], notes: list[dict]) -> dict:
    model = get_model()
    msg_text = " ".join(m["message"] for m in messages)
    note_text = " ".join(n["comment"] for n in notes)
    msg = model.predict(msg_text).as_dict() if msg_text else None
    note = model.predict(note_text).as_dict() if note_text else None

    msg_ok = bool(msg and _informative(msg))
    note_ok = bool(note and _informative(note))
    alternative = None

    if msg_ok and note_ok and msg["label"] == note["label"]:
        category = msg["label"]
        confidence = 1 - (1 - msg["confidence"]) * (1 - note["confidence"])
        clarify = False
        verdict = "Сообщение станка и заметка мастера указывают на одну причину."
    elif msg_ok and note_ok:
        category, alternative = note["label"], msg["label"]
        confidence = note["confidence"] * (1 - msg["confidence"] / 2)
        clarify = True
        verdict = (f"Источники противоречат друг другу: станок - {LABELS_RU[msg['label']].lower()}, "
                   f"мастер - {LABELS_RU[note['label']].lower()}. Предлагаем уточнить причину; "
                   f"по умолчанию подсказываем вариант из заметки мастера.")
    elif note_ok:
        category, confidence, clarify = note["label"], note["confidence"] * 0.9, False
        verdict = ("Причина определена по заметке мастера; сообщение станка её не уточняет."
                   if msg else "Причина определена по заметке мастера; сообщения станка нет.")
    elif msg_ok:
        category, confidence = msg["label"], msg["confidence"] * 0.8
        clarify = confidence < 0.6
        verdict = ("Причина определена только по сообщению станка: заметка мастера не содержит "
                   "подробностей." if note else "Причина определена только по сообщению станка: "
                   "заметки мастера нет.")
        if clarify:
            verdict += " Уверенность низкая - подтвердите причину."
    else:
        category, confidence, clarify = "other", 0.0, True
        verdict = "Ни сообщение станка, ни заметка мастера не называют причину. Уточните её у смены."

    parts = []
    for name, pred, text in (("Станок", msg, msg_text), ("Мастер", note, note_text)):
        if pred:
            cue = f" (ключевые слова: {', '.join(pred['cues'])})" if pred["cues"] else ""
            parts.append(f"{name}: {_quote(text)} → {pred['label_ru'].lower()}, "
                         f"{pred['confidence']:.0%}{cue}.")
    explanation = " ".join([verdict, *parts])

    return {"category": category, "confidence": round(confidence, 3), "needs_clarification": clarify,
            "alternative": alternative, "explanation": explanation,
            "machine": msg, "master": note, "model_version": model.version}


def analyze_shift(conn: sqlite3.Connection, shift_id: str, force: bool = False) -> int:
    """Анализирует закрытые остановки смены, у которых ещё нет вывода (или все - при force)."""
    data = load_shift(conn, shift_id)
    if data is None:
        return 0
    matched = match_stops(data.states, data.messages, data.notes)
    model_version = get_model().version
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    count = 0
    with conn:
        for rid, links in matched.items():
            prev = data.analysis.get(rid)
            fingerprint = json.dumps([[m["record_id"] for m in links["messages"]],
                                      [n["record_id"] for n in links["notes"]]])
            if prev and not force and prev["model_version"] == model_version:
                if json.loads(prev["details_json"]).get("fingerprint") == fingerprint:
                    continue
            res = analyze_stop(links["messages"], notes_for_ai(links["notes"]))
            details = {k: res[k] for k in ("machine", "master", "alternative")}
            details["fingerprint"] = fingerprint
            conn.execute(
                """INSERT INTO stop_analysis (stop_record_id, shift_id, ai_category, ai_confidence,
                       needs_clarification, explanation, details_json, model_version, analyzed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(stop_record_id) DO UPDATE SET ai_category=excluded.ai_category,
                       ai_confidence=excluded.ai_confidence,
                       needs_clarification=excluded.needs_clarification,
                       explanation=excluded.explanation, details_json=excluded.details_json,
                       model_version=excluded.model_version, analyzed_at=excluded.analyzed_at""",
                (rid, shift_id, res["category"], res["confidence"], int(res["needs_clarification"]),
                 res["explanation"], json.dumps(details, ensure_ascii=False), model_version, now))
            count += 1
    return count
