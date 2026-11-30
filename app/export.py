"""Выгрузка в Excel (.xlsx): отчёт по смене и сводка за период.

Отчёт смены - то же, что на экране «Смена», в виде, привычном для планового отдела:
  * «Итоги»   - исходные числа смены и живые формулы Excel для доступности, производительности,
                качества и OEE. Формулы те же, что в app/oee.py, поэтому любое число можно
                проверить или пересчитать прямо в файле (поменяйте «Работа, мин» - OEE пересчитается);
  * «Потери»  - куда ушёл выпуск в изделиях и в тенге (лента «Куда ушёл выпуск»); цена изделия -
                ячейка на листе «Итоги», поменяйте её - тенге пересчитаются;
  * «Остановки» - каждая остановка: сообщение станка, заметка мастера, подсказка ИИ,
                итоговая причина и кто её определил;
  * «Медленные циклы» - серии циклов дольше нормы.
Сводка за период - листы «По дням», «Смены» и «Остановки» по всем сменам из CSV.

Файлы строятся в памяти через openpyxl и сразу отдаются браузеру, на диск ничего не пишется.
"""
from __future__ import annotations

import io
from datetime import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from . import config
from .oee import UNCLASSIFIED

LABELS = {**config.CATEGORIES, UNCLASSIFIED: "Требует уточнения"}
SOURCE = {"master": "Мастер", "ai": "ИИ", "pending": "Ждёт решения мастера"}

# Оформление: те же цвета, что в интерфейсе (табло - графит, остановка - красный).
HEAD_FILL = PatternFill("solid", fgColor="262C30")
HEAD_FONT = Font(bold=True, color="FFFFFF")
TITLE_FONT = Font(bold=True, size=14)
KEY_FILL = PatternFill("solid", fgColor="FDF3DC")
WARN_FONT = Font(color="9A3412")
THIN = Side(style="thin", color="C9CFC8")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
PCT = "0.0%"
INT = "#,##0"
DEC = "#,##0.0"


def _dt(iso: str | None) -> datetime | None:
    """ISO-время из базы → время без пояса для Excel (время местное, как на станке)."""
    return datetime.fromisoformat(iso).replace(tzinfo=None) if iso else None


def _table(ws: Worksheet, row: int, headers: list[str], rows: list[list], formats: dict[int, str] | None = None,
           widths: list[int] | None = None) -> int:
    """Таблица с тёмной шапкой, рамками, фильтром и закреплённой шапкой. Возвращает следующую свободную строку."""
    for col, h in enumerate(headers, 1):
        c = ws.cell(row=row, column=col, value=h)
        c.fill, c.font, c.border = HEAD_FILL, HEAD_FONT, BOX
        c.alignment = Alignment(vertical="center", wrap_text=True)
    for r, values in enumerate(rows, row + 1):
        for col, v in enumerate(values, 1):
            c = ws.cell(row=r, column=col, value=v)
            c.border = BOX
            c.alignment = Alignment(vertical="top", wrap_text=isinstance(v, str) and len(v) > 30)
            if formats and col in formats:
                c.number_format = formats[col]
    last = row + max(len(rows), 1)
    ws.auto_filter.ref = f"A{row}:{get_column_letter(len(headers))}{last}"
    ws.freeze_panes = ws.cell(row=row + 1, column=1)
    for col, w in enumerate(widths or [], 1):
        ws.column_dimensions[get_column_letter(col)].width = w
    return last + 1


def _stop_rows(rep: dict, with_shift: bool) -> list[list]:
    sh, piece_s = rep["shift"], rep["output"]["ideal_piece_s"]
    rows = []
    for s in rep["stops"]:
        ai = s.get("ai") or {}
        dec = s.get("decision") or {}
        row = [
            s["record_id"], _dt(s["start"]), _dt(s["end"]), s["minutes"],
            round(s["minutes"] * 60 / piece_s) if piece_s else None,
            "; ".join(m["message"] for m in s["messages"]) or "-",
            "; ".join(n["comment"] for n in s["notes"]) or "-",
            LABELS.get(ai.get("category"), "-") if ai else "-",
            ai.get("confidence"),
            LABELS.get(s["category"], s["category"]),
            SOURCE.get(s["category_source"], s["category_source"]),
            dec.get("comment") or "",
        ]
        rows.append([sh["shift_id"], sh["machine_id"], *row] if with_shift else row)
    return rows


STOP_HEADERS = ["Остановка", "Начало", "Конец", "Минут", "Недоделано изделий", "Сообщение станка",
                "Заметка мастера", "Подсказка ИИ", "Уверенность ИИ", "Причина", "Кто определил",
                "Комментарий мастера"]
STOP_WIDTHS = [11, 17, 17, 8, 12, 34, 42, 18, 12, 20, 18, 30]


def _stop_formats(offset: int) -> dict[int, str]:
    return {2 + offset: "dd.mm.yyyy hh:mm", 3 + offset: "dd.mm.yyyy hh:mm", 4 + offset: DEC,
            5 + offset: INT, 9 + offset: "0%"}


def _save(wb: Workbook) -> bytes:
    wb.calculation.fullCalcOnLoad = True    # Excel пересчитает формулы при открытии
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def shift_workbook(rep: dict, price_kzt: float) -> bytes:
    sh, t, o, k = rep["shift"], rep["time"], rep["output"], rep["oee"]
    wb = Workbook()

    # ---------- Итоги: исходные числа + формулы OEE ----------
    ws = wb.active
    ws.title = "Итоги"
    ws["A1"] = f"Разбор смены {sh['shift_id']}, станок {sh['machine_id']}"
    ws["A1"].font = TITLE_FONT
    ws["A2"] = (f"{sh['product']}, {_dt(sh['start']):%d.%m.%Y %H:%M}-{_dt(sh['end']):%H:%M}"
                + (" · смена ещё идёт, данные на момент выгрузки" if rep["in_progress"] else ""))
    # Строки 5…: показатель, значение, как считается. Ссылки на ячейки ниже - по номерам этих строк.
    inputs = [
        ("План годных, шт", o["target_good"], INT, "shifts.target_good"),
        ("Произведено, шт", o["produced"], INT, "сводка ОТК (quality.produced)"),
        ("Брак, шт", o["rejected"], INT, "сводка ОТК (quality.rejected)"),
        ("Годные, шт", "=B6-B7", INT, "произведено - брак"),
        ("Недовыпуск, шт", "=MAX(0,B5-B8)", INT, "план - годные"),
        ("Плановое время, мин", t["planned_minutes"], DEC, "смена минус плановые перерывы"),
        ("Работа, мин", t["run_minutes"], DEC, "сумма состояний RUN"),
        ("Остановки, мин", t["stop_minutes"], DEC, "сумма состояний STOP"),
        ("Без связи, мин", t["no_signal_minutes"], DEC, "NO_SIGNAL: в OEE не входит, показывается отдельно"),
        ("Идеальное время на изделие, с", o["ideal_piece_s"], "0.00", "идеальный цикл / число гнёзд формы"),
        ("Доступность", "=IF(B11+B12=0,\"\",B11/(B11+B12))", PCT, "работа / (работа + остановки)"),
        ("Производительность", "=IF(B11=0,\"\",B6*B14/(B11*60))", PCT, "произведено × идеальное время / время работы"),
        ("Качество", "=IF(B6=0,\"\",B8/B6)", PCT, "годные / произведено"),
        ("OEE", "=IF(OR(B15=\"\",B16=\"\",B17=\"\"),\"\",B15*B16*B17)", PCT, "доступность × производительность × качество"),
        ("Выполнение плана", "=IF(B5=0,\"\",B8/B5)", PCT, "годные / план"),
        ("Цена изделия, ₸", price_kzt, INT, "цена годного изделия; поменяйте - тенге пересчитаются"),
        ("Недовыпуск, ₸", "=B9*B20", INT, "недовыпуск × цена изделия"),
    ]
    _table(ws, 4, ["Показатель", "Значение", "Как считается"],
           [[name, val, how] for name, val, _, how in inputs], widths=[32, 14, 52])
    ws.auto_filter.ref = None
    for i, (_, _, fmt, _) in enumerate(inputs):
        ws.cell(row=5 + i, column=2).number_format = fmt
    for r in (9, 18, 21):      # недовыпуск, OEE и недовыпуск в тенге - главное, выделяем
        for col in (1, 2, 3):
            ws.cell(row=r, column=col).fill = KEY_FILL
        ws.cell(row=r, column=2).font = Font(bold=True)
    row = 5 + len(inputs) + 1
    ws.cell(row=row, column=1, value="Значения доступности, производительности, качества и OEE - формулы Excel, "
                                     "их можно проверить и пересчитать.").font = Font(italic=True, color="5D676C")
    for w in rep["warnings"]:
        row += 1
        ws.cell(row=row, column=1, value="⚠ " + w).font = WARN_FONT

    # ---------- Потери в изделиях и тенге ----------
    ws = wb.create_sheet("Потери")
    ws["A1"] = f"Куда ушёл выпуск, смена {sh['shift_id']}: из {o['theoretical_max']:,.0f} изделий за плановое время".replace(",", " ")
    ws["A1"].font = TITLE_FONT
    lp = rep["losses_pieces"]
    rows = [["Годные", o["good"], "выпущено и принято ОТК"],
            ["Брак", lp["quality"], "по сводке ОТК"],
            ["Медленные циклы", round(lp["speed"]), f"{rep['slow_cycles']['count']} циклов дольше нормы"]]
    for c in rep["downtime_by_category"]:
        rows.append([f"Остановки: {c['label']}", c["pieces"], f"{c['minutes']:.0f} мин простоя"])
    if lp["no_data"]:
        rows.append(["Нет данных со станка", round(lp["no_data"]), f"{t['no_signal_minutes']:.0f} мин без связи"])
    n = len(rows)
    total = 4 + n               # строка «Итого»: шапка в 3-й строке, данные с 4-й
    for i, r in enumerate(rows):
        r.insert(2, f"=B{4 + i}*'Итоги'!$B$20")
        r.insert(3, f"=IF($B${total}=0,\"\",B{4 + i}/$B${total})")
    last = _table(ws, 3, ["Куда", "Изделий", "Тенге", "Доля от максимума", "Пояснение"], rows,
                  formats={2: INT, 3: INT, 4: PCT}, widths=[30, 12, 14, 18, 40])
    ws.auto_filter.ref = None
    ws.cell(row=last, column=1, value="Итого (теоретический максимум)").font = Font(bold=True)
    ws.cell(row=last, column=2, value=f"=SUM(B4:B{last - 1})").number_format = INT
    ws.cell(row=last, column=2).font = Font(bold=True)
    ws.cell(row=last, column=3, value=f"=SUM(C4:C{last - 1})").number_format = INT
    ws.cell(row=last, column=3).font = Font(bold=True)
    ws.cell(row=last + 1, column=1, value="План годных")
    ws.cell(row=last + 1, column=2, value=o["target_good"]).number_format = INT

    # ---------- Остановки ----------
    ws = wb.create_sheet("Остановки")
    _table(ws, 1, STOP_HEADERS, _stop_rows(rep, with_shift=False), formats=_stop_formats(0), widths=STOP_WIDTHS)

    # ---------- Медленные циклы ----------
    ws = wb.create_sheet("Медленные циклы")
    sc = rep["slow_cycles"]
    rows = [[s["from_cycle"], s["to_cycle"], s["count"], _dt(s["end"]), s["avg_cycle_s"], round(s["lost_s"] / 60, 1)]
            for s in sc["series"]]
    last = _table(ws, 1, ["С цикла", "По цикл", "Циклов", "Закончилась", "Средний цикл, с", "Потеряно, мин"],
                  rows, formats={4: "dd.mm.yyyy hh:mm", 5: "0.0", 6: "0.0"}, widths=[10, 10, 10, 17, 16, 15])
    ws.cell(row=last + 1, column=1,
            value=f"Норма цикла {sh['ideal_cycle_s']:g} с; медленным считается цикл дольше {sc['threshold_s']:g} с. "
                  f"Всего медленных циклов: {sc['count']}, потеряно {sc['lost_minutes']:.0f} мин.")
    return _save(wb)


def period_workbook(summary: dict, reports: list[dict]) -> bytes:
    """Сводка за период: по дням, по сменам и все остановки одним списком."""
    wb = Workbook()
    cats = list(config.CATEGORIES) + [UNCLASSIFIED]

    ws = wb.active
    ws.title = "По дням"
    rows = []
    for d in summary["days"]:
        rows.append([datetime.fromisoformat(d["date"]), d["oee"], d["target_good"], d["good"], d["shortfall"],
                     d["rejected"], d["stop_minutes"], *[d["downtime"].get(c, 0) for c in cats],
                     d["pending_stops"], "да" if d["incomplete_data"] else ""])
    fm = {1: "dd.mm.yyyy", 2: PCT, 3: INT, 4: INT, 5: INT, 6: INT, 7: DEC}
    fm.update({8 + i: DEC for i in range(len(cats))})
    _table(ws, 1, ["День", "OEE", "План годных", "Факт годных", "Недовыпуск", "Брак", "Простой, мин",
                   *[f"{LABELS[c]}, мин" for c in cats], "Ждут мастера", "Неполные данные"],
           rows, formats=fm, widths=[12, 9, 12, 12, 12, 9, 12, 11, 13, 15, 9, 18, 12, 14])

    ws = wb.create_sheet("Смены")
    rows = []
    for d in summary["days"]:
        for s in d["shifts"]:
            rows.append([s["shift_id"], s["machine_id"], s["product"], _dt(s["start"]), s["oee"], s["availability"],
                         s["performance"], s["quality"], s["target_good"], s["good"], s["shortfall"], s["rejected"],
                         s["stops"], s["stop_minutes"], s["pending_stops"], s["coverage"]])
    _table(ws, 1, ["Смена", "Станок", "Изделие", "Начало", "OEE", "Доступность", "Производит.", "Качество",
                   "План годных", "Факт годных", "Недовыпуск", "Брак", "Остановок", "Простой, мин",
                   "Ждут мастера", "Покрытие данными"],
           rows, formats={4: "dd.mm.yyyy hh:mm", 5: PCT, 6: PCT, 7: PCT, 8: PCT, 9: INT, 10: INT, 11: INT,
                          12: INT, 14: DEC, 16: "0%"},
           widths=[8, 9, 11, 17, 8, 12, 12, 10, 12, 12, 12, 8, 10, 12, 12, 16])

    ws = wb.create_sheet("Остановки")
    rows = [r for rep in reports for r in _stop_rows(rep, with_shift=True)]
    _table(ws, 1, ["Смена", "Станок", *STOP_HEADERS], rows, formats=_stop_formats(2), widths=[8, 9, *STOP_WIDTHS])
    return _save(wb)
