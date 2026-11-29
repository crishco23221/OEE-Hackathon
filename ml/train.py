"""Переобучение классификатора причин остановок.

    python -m ml.train            # обучить, показать кросс-валидацию и сохранить модель
"""
from __future__ import annotations

import joblib
from sklearn.model_selection import StratifiedKFold

from app import config
from app.classifier import StopReasonModel, load_training_data, train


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
    config.MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, config.MODEL_PATH)
    print(f"Модель {model.version} сохранена в {config.MODEL_PATH}")


if __name__ == "__main__":
    main()
