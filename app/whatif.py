"""«Что, если…»: как изменился бы выпуск, если убрать часть потерь, и минимальный рецепт выполнения плана.

Модель - те же формулы OEE, что в app/oee.py, только с «исправленными» исходными числами:
    работа'  = работа + возвращённые минуты остановок        (станок работал бы вместо простоя)
    P'       = P + (1 - P) × s                                (s - доля устранённых замедлений, 0…1)
    брак'    = доля брака × (1 - b)                            (b - доля устранённого брака, 0…1)
    выпуск'  = работа' × 60 / идеальное время изделия × P'
    годные'  = выпуск' × (1 - брак')
    OEE'     = работа' / (работа + остановки) × P' × (1 - брак')
Возвращённые минуты идут с фактической скоростью и долей брака смены - без лишнего оптимизма.
Без изменений модель даёт ровно фактические числа (S01: 1 368 годных, OEE 76 %).

Пути к плану - жадный подбор: берём рычаги по убыванию того, сколько изделий даёт каждый целиком,
пока годных не хватит на план; последний рычаг подбираем частично (делением пополам).
Считаем три пути: только через простои, только через скорость и брак, и с наименьшим числом действий.
S01: «убрать поломку (30 мин) и сократить ожидание сырья на 9 мин» или «ускорить 90 % медленных циклов».
Минуты без связи рычагом не считаются: что там происходило, неизвестно.
"""
from __future__ import annotations

STOP_PREFIX = "stop:"


def _pieces(n: float) -> str:
    """«изделие / изделия / изделий» по правилам русского языка."""
    n = int(round(n))
    if n % 10 == 1 and n % 100 != 11:
        return "изделие"
    return "изделия" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "изделий"


def _base(rep: dict) -> dict | None:
    t, o, k = rep["time"], rep["output"], rep["oee"]
    observed = t["run_minutes"] + t["stop_minutes"]
    if not observed or not o["ideal_piece_s"] or k["performance"] is None:
        return None
    return {"run": t["run_minutes"], "observed": observed, "piece_s": o["ideal_piece_s"],
            "p": k["performance"], "reject": (o["rejected"] / o["produced"]) if o["produced"] else 0.0,
            "target": o["target_good"]}


def simulate(base: dict, stop_minutes: float = 0.0, speed: float = 0.0, quality: float = 0.0) -> dict:
    """Годные и OEE при возвращённых минутах остановок, доле устранённых замедлений и брака."""
    run = base["run"] + stop_minutes
    p = base["p"] + (1 - base["p"]) * speed if base["p"] < 1 else base["p"]
    reject = base["reject"] * (1 - quality)
    produced = run * 60 / base["piece_s"] * p
    good = produced * (1 - reject)
    return {"good": good, "oee": run / base["observed"] * p * (1 - reject)}


def _levers(rep: dict) -> list[dict]:
    o, sc = rep["output"], rep["slow_cycles"]
    levers = [{"id": STOP_PREFIX + c["category"], "label": c["label"], "kind": "stop", "unit": "мин",
               "max": c["minutes"]} for c in rep["downtime_by_category"] if c["minutes"] > 0]
    if rep["oee"]["performance"] is not None and rep["oee"]["performance"] < 1:
        levers.append({"id": "speed", "label": "Медленные циклы", "kind": "speed", "unit": "%", "max": 100,
                       "hint": f"{sc['count']} циклов дольше нормы"})
    if o["rejected"]:
        levers.append({"id": "quality", "label": "Брак", "kind": "quality", "unit": "%", "max": 100,
                       "hint": f"{o['rejected']} {_pieces(o['rejected'])} по сводке ОТК"})
    return levers


def _apply(base: dict, levers: list[dict], amounts: dict[str, float]) -> dict:
    stop = sum(amounts.get(lv["id"], 0) for lv in levers if lv["kind"] == "stop")
    return simulate(base, stop, amounts.get("speed", 0) / 100, amounts.get("quality", 0) / 100)


def _recipe(base: dict, levers: list[dict], subset: list[dict], target: float) -> list[dict] | None:
    """Жадный подбор по рычагам subset (по убыванию отдачи); последний - частично. None - плана не достичь."""
    amounts: dict[str, float] = {}
    for lv in sorted(subset, key=lambda x: -x["gain"]):
        amounts[lv["id"]] = lv["max"]
        if _apply(base, levers, amounts)["good"] >= target:
            lo, hi = 0.0, lv["max"]
            for _ in range(40):
                mid = (lo + hi) / 2
                amounts[lv["id"]] = mid
                lo, hi = (lo, mid) if _apply(base, levers, amounts)["good"] >= target else (mid, hi)
            step = 1 if lv["kind"] == "stop" else 5     # округляем вверх до целой минуты / 5 %
            amounts[lv["id"]] = min(lv["max"], -(-hi // step) * step)
            return [{"id": lid, "amount": amt} for lid, amt in amounts.items() if amt > 0]
    return None


def build(rep: dict) -> dict | None:
    """Блок «Что, если» для отчёта смены: исходные числа модели, рычаги и рецепт плана."""
    base = _base(rep)
    if base is None:
        return None
    levers = _levers(rep)
    for lv in levers:
        lv["gain"] = round(_apply(base, levers, {lv["id"]: lv["max"]})["good"] - _apply(base, levers, {})["good"], 1)
    levers.sort(key=lambda lv: -lv["gain"])

    target = base["target"]
    current = _apply(base, levers, {})["good"]
    best = _apply(base, levers, {lv["id"]: lv["max"] for lv in levers})["good"]
    routes: list[dict] = []
    if current < target <= best:
        options = [("Убрать простои", [lv for lv in levers if lv["kind"] == "stop"]),
                   ("Ускорить циклы и снизить брак", [lv for lv in levers if lv["kind"] != "stop"]),
                   ("Меньше всего действий", levers)]
        seen = set()
        for title, subset in options:
            steps = _recipe(base, levers, subset, target)
            key = tuple((st["id"], st["amount"]) for st in steps or [])
            if steps and key not in seen:
                seen.add(key)
                routes.append({"title": title, "steps": steps,
                               "good": round(_apply(base, levers, {st["id"]: st["amount"] for st in steps})["good"], 1)})
    return {"base": base, "levers": levers, "current_good": round(current, 1), "best_good": round(best, 1),
            "target": target, "reachable": best >= target, "routes": routes}
