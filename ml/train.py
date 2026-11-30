"""Переобучение классификатора причин остановок.

    python -m ml.train            # обучить, показать точность и сохранить модель

Две оценки точности:
  * 5-fold кросс-валидация на обучающих примерах (ml/train_data.csv);
  * отложенная выборка ml/holdout.csv - 40 фраз, написанных отдельно и НЕ входящих в обучение.
    Она ближе всего к работе на новых сменах: модель видит эти формулировки впервые.
"""
from __future__ import annotations

import joblib
from sklearn.model_selection import StratifiedKFold

from app import config
from app.classifier import StopReasonModel, load_training_data, train

HOLDOUT_PATH = config.ROOT / "ml" / "holdout.csv"


def holdout_accuracy(model: StopReasonModel) -> tuple[float, list[tuple[str, str, str]]]:
    """Доля верных ответов на отложенной выборке и список ошибок (текст, ожидалось, получено)."""
    texts, labels = load_training_data(HOLDOUT_PATH)
    errors = [(t, want, got) for t, want in zip(texts, labels) if (got := model.predict(t).label) != want]
    return 1 - len(errors) / len(texts), errors


def main() -> None:
    texts, labels = load_training_data()
    correct = total = 0
    for tr, te in StratifiedKFold(n_splits=5, shuffle=True, random_state=0).split(texts, labels):
        m = StopReasonModel().fit([texts[i] for i in tr], [labels[i] for i in tr])
        for i in te:
            correct += m.predict(texts[i]).label == labels[i]
            total += 1
    print(f"Примеров: {len(texts)}; точность 5-fold CV: {correct / total:.1%}")

    model = train()
    acc, errors = holdout_accuracy(model)
    print(f"Отложенная выборка (новые фразы, не из обучения): {acc:.1%}")
    for text, want, got in errors:
        print(f"  ошибка: «{text}» - ожидалось {want}, модель: {got}")

    config.MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, config.MODEL_PATH)
    print(f"Модель {model.version} сохранена в {config.MODEL_PATH}")


if __name__ == "__main__":
    main()
