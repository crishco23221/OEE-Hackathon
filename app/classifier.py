"""Классификатор причины остановки по тексту (сообщение станка или заметка мастера).

Модель: TF-IDF по основам слов (1-2-граммы) + TF-IDF по символьным 3-5-граммам
→ логистическая регрессия. Символьные n-граммы устойчивы к русским окончаниям и опечаткам,
а словесные признаки дают человекочитаемое объяснение («давлен…», «бункер…»).

Классы: breakdown, changeover, material, other и служебный none - «текст не содержит причины»
(«Цикл остановлен с панели», «Вернулись к работе»). none нужен, чтобы неинформативная запись
не перетягивала решение на себя.

Модель обучается за доли секунды на ml/train_data.csv и хранится в ml/stop_reason_model.joblib.
Заменить её на дообученную на реальных данных завода - значит пополнить CSV и запустить
`python -m ml.train`.
"""
from __future__ import annotations

import csv
import hashlib
import re
import warnings
from dataclasses import dataclass
from pathlib import Path

import joblib
import numpy as np
import sklearn
from scipy.sparse import hstack
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression

from . import config

LABELS_RU = {**config.CATEGORIES, "none": "Нет причины в тексте"}
_WORD = re.compile(r"[а-яa-z0-9]+")


def normalize(text: str) -> str:
    return text.lower().replace("ё", "е")


def stem(word: str) -> str:
    # Грубая, но предсказуемая основа: первые 6 букв. Для коротких производственных фраз хватает.
    return word[:6]


def word_tokens(text: str) -> list[str]:
    return [stem(w) for w in _WORD.findall(normalize(text)) if len(w) > 2]


@dataclass
class Prediction:
    label: str
    confidence: float
    probabilities: dict[str, float]
    cues: list[str]          # слова исходного текста, сильнее всего повлиявшие на вывод

    def as_dict(self) -> dict:
        return {"label": self.label, "label_ru": LABELS_RU[self.label],
                "confidence": round(self.confidence, 3),
                "probabilities": {k: round(v, 3) for k, v in self.probabilities.items()},
                "cues": self.cues}


class StopReasonModel:
    def __init__(self) -> None:
        self.word_vec = TfidfVectorizer(tokenizer=word_tokens, token_pattern=None, lowercase=False,
                                        ngram_range=(1, 2), sublinear_tf=True)
        self.char_vec = TfidfVectorizer(preprocessor=normalize, analyzer="char_wb",
                                        ngram_range=(3, 5), sublinear_tf=True)
        self.clf = LogisticRegression(C=8.0, max_iter=2000, class_weight="balanced")
        self.version = "untrained"

    # --- обучение
    def _features(self, texts: list[str], fit: bool = False):
        if fit:
            return hstack([self.word_vec.fit_transform(texts), self.char_vec.fit_transform(texts)]).tocsr()
        return hstack([self.word_vec.transform(texts), self.char_vec.transform(texts)]).tocsr()

    def fit(self, texts: list[str], labels: list[str]) -> "StopReasonModel":
        with warnings.catch_warnings():
            # sklearn 1.5 передаёт в новый scipy устаревший параметр iprint - на результат не влияет
            warnings.filterwarnings("ignore", message="Unknown solver options")
            self.clf.fit(self._features(texts, fit=True), labels)
        digest = hashlib.sha1("\n".join(f"{t}|{l}" for t, l in zip(texts, labels)).encode()).hexdigest()[:8]
        self.version = f"tfidf-logreg-{digest}-skl{sklearn.__version__}"
        return self

    # --- вывод
    def predict(self, text: str) -> Prediction:
        if not text or not text.strip():
            return Prediction("none", 1.0, {"none": 1.0}, [])
        x = self._features([text])
        proba = self.clf.predict_proba(x)[0]
        classes = list(self.clf.classes_)
        idx = int(np.argmax(proba))
        label = classes[idx]
        return Prediction(label, float(proba[idx]), dict(zip(classes, map(float, proba))),
                          self._cues(text, x, idx))

    def _cues(self, text: str, x, class_idx: int, top: int = 3) -> list[str]:
        n_word = len(self.word_vec.vocabulary_)
        coef = self.clf.coef_[class_idx][:n_word]
        row = x[:, :n_word].tocoo()
        contrib = sorted(((v * coef[j], j) for j, v in zip(row.col, row.data)), reverse=True)
        inv = {i: t for t, i in self.word_vec.vocabulary_.items()}
        stems = []
        for score, j in contrib:
            if score <= 0 or len(stems) >= top:
                break
            stems.extend(s for s in inv[j].split() if s not in stems)
        # показываем исходные слова, а не основы
        originals = []
        for w in re.findall(r"[А-Яа-яЁёA-Za-z0-9]+", text):
            if stem(normalize(w)) in stems and w not in originals:
                originals.append(w)
        return originals[:top]


def load_training_data(path: Path = config.TRAIN_DATA_PATH) -> tuple[list[str], list[str]]:
    with path.open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return [r["text"] for r in rows], [r["label"] for r in rows]


def train(path: Path = config.TRAIN_DATA_PATH) -> StopReasonModel:
    texts, labels = load_training_data(path)
    return StopReasonModel().fit(texts, labels)


_model: StopReasonModel | None = None


def get_model() -> StopReasonModel:
    """Загружает сохранённую модель; если её нет или она старее обучающих данных - обучает заново."""
    global _model
    if _model is not None:
        return _model
    path = config.MODEL_PATH
    if path.exists() and path.stat().st_mtime >= config.TRAIN_DATA_PATH.stat().st_mtime:
        _model = joblib.load(path)
    else:
        _model = train()
        path.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(_model, path)
    return _model
