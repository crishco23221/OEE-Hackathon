"use strict";
/*
 * Интерфейс мастера: экран смены, сводка по дням, карточка остановки, живой поток, загрузка CSV.
 * Без сборки и зависимостей — обычный JavaScript.
 *
 * Откуда берутся числа. Страница сама ничего не считает: все метрики приходят готовыми из API,
 * а API считает их из таблиц SQLite (схема — docs/DB_SCHEMA.md):
 *   GET /api/shifts/{id} → app/oee.py, функция compute()      — всё для экрана смены;
 *   GET /api/days        → app/reports.py, daily_summary()     — сводка по дням.
 * У каждого блока ниже в комментарии указано, из каких таблиц и по какой формуле пришло число.
 */

/* ===================== роль (вместо логина на этапе прототипа) ===================== */
// Выбранная роль хранится в браузере и уходит на сервер в заголовке X-Role.
// Мастер: разбор смен и решения по остановкам. Администратор: ещё загрузка CSV и эмулятор.
let role = "master";
try { role = localStorage.getItem("oee-role") === "admin" ? "admin" : "master"; } catch { /* приватный режим */ }

function applyRole() {
  document.body.classList.toggle("role-admin", role === "admin");
  document.body.classList.toggle("role-master", role === "master");
  document.getElementById("roleSelect").value = role;
}

const CAT = {
  breakdown:   { label: "Поломка",           color: "var(--c-breakdown)",   hint: "авария, ремонт, течь" },
  changeover:  { label: "Переналадка",       color: "var(--c-changeover)",  hint: "смена формы, наладка" },
  material:    { label: "Ожидание сырья",    color: "var(--c-material)",    hint: "нет гранулы, бункер" },
  other:       { label: "Иное",              color: "var(--c-other)",       hint: "организационные причины" },
  unclassified:{ label: "Требует уточнения", color: "var(--c-unclassified)" },
  in_progress: { label: "Идёт сейчас",       color: "var(--c-in_progress)" },
};
const SRC = { master: "мастер", ai: "ИИ", pending: "" };

const $ = (id) => document.getElementById(id);
const pct = (x, d = 1) => (x == null ? "—" : (x * 100).toFixed(d).replace(".", ",") + " %");
const num = (x) => (x == null ? "—" : Math.round(x).toLocaleString("ru-RU"));
const fmtMin = (m) => (Math.round(m * 10) / 10).toString().replace(".", ",");
const hhmm = (iso) => iso.slice(11, 16);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const chip = (cat, src) =>
  `<span class="chip" style="--dot:${CAT[cat]?.color}">${esc(CAT[cat]?.label ?? cat)}</span>` +
  (src && SRC[src] ? `<span class="src-tag">${SRC[src]}</span>` : "");

async function api(path, opts = {}) {
  const r = await fetch(path, { ...opts, headers: { ...(opts.headers || {}), "X-Role": role } });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  return r.json();
}

let report = null;        // текущий отчёт по смене
let currentShift = null;
let openStopId = null;
let chosenCat = null;

applyRole();
$("roleSelect").addEventListener("change", (e) => {
  role = e.target.value;
  try { localStorage.setItem("oee-role", role); } catch { /* не страшно: роль просто не запомнится */ }
  applyRole();
  // мастер не видит вкладку загрузки — если она была открыта, возвращаемся к смене
  if (role === "master" && !$("tab-import").classList.contains("hidden")) showTab("shift");
});

/* ===================== вкладки и выбор смены ===================== */
document.querySelectorAll(".tab").forEach((b) =>
  b.addEventListener("click", () => showTab(b.dataset.tab)));
function showTab(name) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tabpanel").forEach((p) => p.classList.toggle("hidden", p.id !== "tab-" + name));
  if (name === "shift" && currentShift) loadShift(currentShift);
  if (name === "days") loadDays();
}

/* ===================== по дням =====================
 * Данные: GET /api/days → app/reports.py, daily_summary(). Для каждой смены дня сервер
 * выполняет тот же расчёт, что и для экрана смены (oee.compute), и складывает результаты:
 *   OEE дня       = Σ(OEE смены × наблюдаемое время смены) / Σ наблюдаемое время,
 *                   где наблюдаемое время = RUN + STOP из таблицы states;
 *   план / факт   = Σ shifts.target_good / Σ годных (quality.produced − quality.rejected);
 *   недовыпуск    = Σ недовыпусков смен (перевыполнение одного станка не прячет отставание другого);
 *   простой       = Σ минут STOP из states, по причинам — по stop_decisions, иначе по stop_analysis.
 */
const dayLabel = (d, opts) => new Date(d + "T00:00:00").toLocaleDateString("ru-RU", opts);

async function loadDays() {
  const machine = $("daysMachine").value;
  const r = await api("/api/days" + (machine ? "?machine_id=" + encodeURIComponent(machine) : ""));
  if ($("daysMachine").options.length === 1) {
    $("daysMachine").innerHTML += r.machines.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join("");
  }
  renderDaysChart(r.days);
  renderDayCards(r.days);
}
$("daysMachine").addEventListener("change", loadDays);

function renderDaysChart(days) {
  if (!days.length) { $("daysChart").innerHTML = '<span class="hint">Нет смен</span>'; return; }
  $("daysChart").innerHTML = days.map((d) => `
    <div class="dc-col" data-date="${d.date}" title="Перейти к ${esc(dayLabel(d.date, { day: "numeric", month: "long" }))}">
      <span class="dc-val">${d.oee == null ? "—" : Math.round(d.oee * 100) + "%"}</span>
      <div class="dc-bar" style="height:${(d.oee || 0) * 100}%"></div>
      <span class="dc-date">${esc(dayLabel(d.date, { day: "numeric", month: "short" }))}</span>
    </div>`).join("");
  $("daysChart").querySelectorAll(".dc-col").forEach((c) =>
    c.addEventListener("click", () => document.getElementById("day-" + c.dataset.date)?.scrollIntoView({ behavior: "smooth" })));
}

function renderDayCards(days) {
  $("daysList").innerHTML = days.map((d) => {
    const total = Object.values(d.downtime).reduce((a, b) => a + b, 0) || 1;
    const stack = Object.entries(d.downtime).map(([c, m]) =>
      `<i style="width:${(m / total) * 100}%;background:${CAT[c]?.color}" title="${esc(CAT[c]?.label)}: ${fmtMin(m)} мин"></i>`).join("");
    const legend = Object.entries(d.downtime).map(([c, m]) =>
      `<span>${chip(c)} <b>${fmtMin(m)} мин</b></span>`).join("");
    const rows = d.shifts.map((s) => `
      <tr class="row" data-id="${esc(s.shift_id)}">
        <td><b>${esc(s.shift_id)}</b> · ${esc(s.machine_id)}<div class="hint">${esc(s.product)}, ${hhmm(s.start)}–${hhmm(s.end)}</div></td>
        <td class="num"><b>${pct(s.oee, 0)}</b></td>
        <td class="num hide-sm">${num(s.good)} / ${num(s.target_good)}</td>
        <td class="num">${s.shortfall ? `<span style="color:var(--bad)">−${num(s.shortfall)}</span>` : "0"}</td>
        <td class="num hide-sm">${fmtMin(s.stop_minutes)} мин${s.pending_stops ? ` <span class="flag">уточнить: ${s.pending_stops}</span>` : ""}</td>
      </tr>`).join("");
    return `
    <div class="card day-card" id="day-${d.date}">
      <div class="card-head">
        <h2>${esc(dayLabel(d.date, { weekday: "long", day: "numeric", month: "long" }))}</h2>
        <span class="hint">${d.shifts.length} ${d.shifts.length === 1 ? "смена" : "смены"}</span>
      </div>
      ${d.incomplete_data ? '<div class="warn">⚠ В одной из смен терялась связь со станком — данные неполные.</div>' : ""}
      <div class="day-kpis">
        <div><span>OEE за день</span><b>${pct(d.oee)}</b></div>
        <div><span>План годных</span><b>${num(d.target_good)}</b></div>
        <div><span>Факт годных</span><b>${num(d.good)}</b></div>
        <div class="${d.shortfall ? "bad" : ""}"><span>Недовыпуск</span><b>${d.shortfall ? "−" + num(d.shortfall) : "0"}</b></div>
        <div><span>Простой</span><b>${fmtMin(d.stop_minutes)} мин</b></div>
      </div>
      <div class="src-label">Простой по причинам${d.pending_stops ? ` · <span class="flag">ждут уточнения: ${d.pending_stops}</span>` : ""}</div>
      <div class="stack">${stack}</div>
      <div class="stack-legend">${legend}</div>
      <table class="day-shifts">
        <thead><tr><th>Смена</th><th class="num">OEE</th><th class="num hide-sm">Годные / план</th><th class="num">Недовыпуск</th><th class="num hide-sm">Простой</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
  }).join("");
  $("daysList").querySelectorAll("tr.row").forEach((tr) => tr.addEventListener("click", () => {
    currentShift = tr.dataset.id; $("shiftSelect").value = currentShift; showTab("shift"); window.scrollTo(0, 0);
  }));
}

async function loadShiftList(selectId) {
  const shifts = await api("/api/shifts");
  const opt = (s) => `<option value="${esc(s.shift_id)}">${esc(s.shift_id)} · ${esc(s.machine_id)} · ${esc(s.product)} · ${s.start.slice(0, 10)}${s.source === "live" ? " · поток" : ""}</option>`;
  $("shiftSelect").innerHTML = shifts.map(opt).join("");
  $("emuShift").innerHTML = shifts.filter((s) => s.source !== "live").map(opt).join("");
  const pick = selectId || currentShift || new URLSearchParams(location.search).get("shift") || shifts[0]?.shift_id;
  if (pick) { $("shiftSelect").value = pick; await loadShift(pick); }
}
$("shiftSelect").addEventListener("change", (e) => loadShift(e.target.value));

async function loadShift(id) {
  currentShift = id;
  history.replaceState(null, "", "?shift=" + encodeURIComponent(id));
  report = await api("/api/shifts/" + encodeURIComponent(id));
  renderShift(report);
}

/* ===================== экран смены =====================
 * Данные: GET /api/shifts/{id} → app/oee.py, compute(). Поля ответа и их источники:
 *   r.time   — минуты по состояниям станка: Σ длительностей RUN / STOP / BREAK / NO_SIGNAL
 *              из таблицы states, обрезанных границами смены (shifts.start … shifts.end);
 *              planned_minutes = shifts.planned_seconds / 60 (перерыв уже вычтен).
 *   r.output — выпуск: produced и rejected из таблицы quality (сводка ОТК),
 *              good = produced − rejected, target_good = shifts.target_good,
 *              shortfall = max(0, target_good − good), ideal_piece_s = ideal_cycle_s / active_cavities.
 *   r.oee    — доступность, производительность, качество и OEE (формулы — в renderShift ниже).
 */
function renderShift(r) {
  const o = r.output, k = r.oee, t = r.time, sh = r.shift;
  $("warnings").innerHTML = r.warnings.map((w) => `<div class="warn">⚠ ${esc(w)}</div>`).join("") +
    (r.in_progress ? `<div class="warn">Смена идёт: данные на ${hhmm(r.as_of)}, план пересчитан на прошедшее время.</div>` : "");

  $("shiftTitle").textContent = `${sh.machine_id} · ${sh.product} · смена ${sh.shift_id}, ${sh.start.slice(0, 10)} ${hhmm(sh.start)}–${hhmm(sh.end)}`;

  // План / факт. План — shifts.target_good; факт — годные = quality.produced − quality.rejected;
  // недовыпуск = план − факт; «план выполнен на» = факт / план.
  $("kTarget").textContent = num(o.target_good);
  $("kGood").textContent = num(o.good);
  $("kShort").textContent = o.shortfall ? "−" + num(o.shortfall) : "0";
  $("kRejected").textContent = num(o.rejected);
  $("attainBar").style.width = Math.min(100, (o.plan_attainment || 0) * 100) + "%";
  $("attainText").textContent = `план выполнен на ${pct(o.plan_attainment)}`;

  // OEE и составляющие (S01: 88,89 % × 90 % × 95 % = 76 %):
  //   доступность        = RUN / (RUN + STOP)                         — states;
  //   производительность = выпуск × идеальное время изделия / RUN    — quality, shifts, states;
  //   качество           = годные / выпуск                            — quality;
  //   OEE                = доступность × производительность × качество.
  $("kOee").textContent = k.oee == null ? "—" : Math.round(k.oee * 100) + "%";
  $("ringFg").style.strokeDashoffset = 326.7 * (1 - (k.oee || 0));
  $("kA").textContent = pct(k.availability, 2); $("bA").style.width = (k.availability || 0) * 100 + "%";
  $("kP").textContent = pct(k.performance, 2);  $("bP").style.width = (k.performance || 0) * 100 + "%";
  $("kQ").textContent = pct(k.quality, 2);      $("bQ").style.width = (k.quality || 0) * 100 + "%";
  $("fA").textContent = `работа ${fmtMin(t.run_minutes)} из ${fmtMin(t.run_minutes + t.stop_minutes)} мин`;
  $("fP").textContent = `${num(o.produced)} изд. × ${fmtMin(o.ideal_piece_s)} с = ${fmtMin(o.produced * o.ideal_piece_s / 60)} мин идеального времени из ${fmtMin(t.run_minutes)}`;
  $("fQ").textContent = `${num(o.good)} годных из ${num(o.produced)}`;

  renderWaterfall(r);
  renderTimeline($("timeline"), r, true);
  renderStops(r);
  renderCategories(r);
  renderCycles(r);
  renderCalc(r);
  if (openStopId) {
    const s = r.stops.find((x) => x.record_id === openStopId);
    if (s) fillDrawer(s, false);
  }
}

/* «Куда ушёл выпуск» — потери в изделиях (r.losses_pieces, считает oee.compute):
 *   теоретический максимум = плановое время / идеальное время изделия   (S01: 27 000 с / 15 с = 1 800);
 *   остановки   = Σ STOP (states) / идеальное время изделия             (S01: 3 000 / 15 = 200);
 *   нет данных  = (NO_SIGNAL + непокрытое журналом время) / идеальное время изделия;
 *   медленные циклы = RUN / идеальное время изделия − выпуск             (S01: 1 600 − 1 440 = 160);
 *   брак        = quality.rejected                                       (S01: 72).
 * Сумма потерь всегда равна «максимум − годные». Разбивка остановок по причинам —
 * r.downtime_by_category (см. renderCategories).
 */
function renderWaterfall(r) {
  const o = r.output, L = r.losses_pieces, max = o.theoretical_max || 1;
  const byCat = r.downtime_by_category;
  const rows = [];
  let level = max;
  rows.push({ label: "Теоретический максимум", from: 0, to: max, cls: "wf-total", val: num(max) });
  const step = (label, v, cls = "wf-loss", sub = []) => {
    if (v <= 0.5) return;
    rows.push({ label, from: level - v, to: level, cls, val: "−" + num(v) });
    let subLevel = level;
    sub.forEach((s) => { rows.push({ label: s.label, from: subLevel - s.v, to: subLevel, cls: cls + " ", val: "−" + num(s.v), sub: true }); subLevel -= s.v; });
    level -= v;
  };
  step("Остановки", L.downtime, "wf-loss",
    byCat.filter((c) => c.category !== "in_progress").map((c) => ({ label: "↳ " + c.label, v: c.pieces })));
  step("Нет данных (связь)", L.no_data, "wf-nodata");
  step("Медленные циклы", L.speed);
  step("Брак", L.quality);
  rows.push({ label: "Годные изделия", from: 0, to: o.good, cls: "wf-good", val: num(o.good) });
  const planLeft = (o.target_good / max) * 100;
  $("waterfall").innerHTML = rows.map((w, i) => `
    <div class="wf-row ${w.sub ? "sub" : ""}">
      <span>${esc(w.label)}</span>
      <div class="wf-track"><div class="wf-bar ${w.cls}" style="left:${(w.from / max) * 100}%;width:${Math.max(0.3, ((w.to - w.from) / max) * 100)}%"></div>
        ${i === rows.length - 1 ? `<div class="wf-plan" style="left:${planLeft}%"><span>план ${num(o.target_good)}</span></div>` : ""}</div>
      <span class="wf-val">${w.val}</span>
    </div>`).join("");
}

/* Хронология: каждый отрезок — строка таблицы states (start, end, state); ширина — доля смены. */
function renderTimeline(el, r, interactive) {
  const s0 = Date.parse(r.shift.start), s1 = Date.parse(r.shift.end), span = s1 - s0;
  const segs = r.timeline.map((seg) => {
    const a = Math.max(0, Date.parse(seg.start) - s0), b = Math.min(span, Date.parse(seg.end) - s0);
    const title = `${hhmm(seg.start)}–${hhmm(seg.end)} · ${fmtMin(seg.seconds / 60)} мин`;
    const sel = seg.record_id === openStopId ? " selected" : "";
    return `<div class="seg st-${seg.state}${sel}" data-id="${esc(seg.record_id)}" title="${esc(title)}"
      style="left:${(a / span) * 100}%;width:${((b - a) / span) * 100}%"></div>`;
  }).join("");
  let ticks = "";
  for (let t = s0; t <= s1; t += 3600e3) {
    const lbl = r.shift.start.slice(11, 13) * 1 + Math.round((t - s0) / 3600e3);
    const odd = Math.round((t - s0) / 3600e3) % 2 ? " odd" : "";
    ticks += `<span class="tick${odd}" style="left:${((t - s0) / span) * 100}%">${String(lbl).padStart(2, "0")}:00</span>`;
  }
  el.style.overflow = "visible";
  el.innerHTML = segs + ticks;
  if (interactive) el.querySelectorAll(".seg.st-STOP").forEach((n) => n.addEventListener("click", () => openStop(n.dataset.id)));
}

/* Таблица остановок: строки states с state = 'STOP'. Минуты — по границам STOP (не по заметке).
 * Причина: последняя запись stop_decisions (решение мастера), если её нет — stop_analysis (вывод ИИ),
 * а если ИИ просит уточнить — «Требует уточнения». См. oee.effective_category(). */
function renderStops(r) {
  const total = r.stops.reduce((a, s) => a + s.minutes, 0);
  $("stopsTotal").textContent = `${r.stops.length} шт. · ${fmtMin(total)} мин`;
  $("stopsBody").innerHTML = r.stops.map((s) => `
    <tr class="row" data-id="${esc(s.record_id)}">
      <td>${hhmm(s.start)}–${hhmm(s.end)}</td>
      <td><b>${fmtMin(s.minutes)}</b></td>
      <td>${chip(s.category, s.category_source)} ${s.ai?.needs_clarification && s.category_source !== "master" ? '<span class="flag">уточнить</span>' : ""}</td>
      <td><span class="link">Разобрать →</span></td>
    </tr>`).join("") || `<tr><td colspan="4" class="hint">Остановок нет</td></tr>`;
  $("stopsBody").querySelectorAll("tr.row").forEach((tr) => tr.addEventListener("click", () => openStop(tr.dataset.id)));
}

/* Простой по причинам (r.downtime_by_category): минуты STOP из states, сгруппированные
 * по действующей причине каждой остановки (решение мастера → вывод ИИ → «требует уточнения»).
 * После решения мастера минуты переходят в новую категорию, а общий простой не меняется. */
function renderCategories(r) {
  const list = r.downtime_by_category;
  const max = Math.max(1, ...list.map((c) => c.minutes));
  const total = list.reduce((a, c) => a + c.minutes, 0);
  $("byCategory").innerHTML = list.map((c) => `
    <div class="cat-row"><span>${chip(c.category)}</span>
      <div class="bar"><i style="width:${(c.minutes / max) * 100}%;background:${CAT[c.category]?.color}"></i></div>
      <b>${fmtMin(c.minutes)} мин</b></div>`).join("") +
    `<div class="cat-row total"><span>Всего простоя</span><span></span><b>${fmtMin(total)} мин</b></div>`;
}

/* Длительность циклов: каждая палочка — строка таблицы cycles (end, duration_s).
 * Цикл замедленный, если duration_s > shifts.ideal_cycle_s × 1,05 (порог OEE_SLOW_CYCLE_FACTOR);
 * потерянное время = Σ (duration_s − ideal_cycle_s) по замедленным циклам. */
function renderCycles(r) {
  const pts = r.cycle_durations, sc = r.slow_cycles, ideal = r.shift.ideal_cycle_s;
  $("cyclesHint").textContent = pts.length
    ? `${pts.length} циклов · идеальный ${ideal} с · замедленных ${sc.count} (потеряно ${fmtMin(sc.lost_minutes)} мин работы)`
    : "циклов нет";
  if (!pts.length) { $("cycleChart").innerHTML = ""; $("slowSeries").innerHTML = ""; return; }
  const s0 = Date.parse(r.shift.start), span = Date.parse(r.shift.end) - s0;
  const maxD = Math.max(ideal * 1.5, ...pts.map((p) => p[1]));
  const W = 1000, H = 160, y = (d) => H - 14 - (d / maxD) * (H - 24);
  const bars = pts.map(([t, d]) => {
    const x = ((Date.parse(t) - s0) / span) * W;
    const slow = d > sc.threshold_s;
    return `<line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${H - 14}" y2="${y(d).toFixed(1)}" stroke="${slow ? "#d64545" : "#2f9e6b"}" stroke-width="1.2"/>`;
  }).join("");
  $("cycleChart").innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
    ${bars}
    <line x1="0" x2="${W}" y1="${y(ideal)}" y2="${y(ideal)}" stroke="#17212b" stroke-dasharray="6 4" stroke-width="1"/>
    <text x="4" y="${y(ideal) - 4}" font-size="11" fill="#637282">идеальный цикл ${ideal} с</text></svg>`;
  $("slowSeries").innerHTML = sc.series.slice(0, 8).map((s) =>
    `<span class="chip" style="--dot:var(--c-breakdown)">циклы ${s.from_cycle}–${s.to_cycle}: ${s.count} шт. по ~${fmtMin(s.avg_cycle_s)} с, −${fmtMin(s.lost_s / 60)} мин</span>`).join("") +
    (sc.series.length > 8 ? `<span class="hint">и ещё ${sc.series.length - 8} серий</span>` : "");
}

/* «Как посчитан OEE»: те же формулы, что и выше, с подставленными числами смены — для проверки руками. */
function renderCalc(r) {
  const o = r.output, k = r.oee, t = r.time;
  const rows = [
    ["Длительность смены", "", `${fmtMin(t.shift_minutes)} мин`],
    ["Плановое время", `смена − перерыв ${fmtMin(t.break_minutes)} мин`, `${fmtMin(t.planned_minutes)} мин`],
    ["Время работы (RUN)", `плановое − остановки ${fmtMin(t.stop_minutes)} мин` + (t.no_signal_minutes ? ` − нет связи ${fmtMin(t.no_signal_minutes)} мин` : ""), `${fmtMin(t.run_minutes)} мин`],
    ["Доступность", `${fmtMin(t.run_minutes)} / ${fmtMin(t.run_minutes + t.stop_minutes)}`, pct(k.availability, 2)],
    ["Идеальное время на изделие", `цикл ${r.shift.ideal_cycle_s} с / ${r.shift.active_cavities} гнезда`, `${fmtMin(o.ideal_piece_s)} с`],
    ["Производительность", `${num(o.produced)} × ${fmtMin(o.ideal_piece_s)} с / ${num(t.run_minutes * 60)} с`, pct(k.performance, 2)],
    ["Качество", `${num(o.good)} / ${num(o.produced)} (брак ${num(o.rejected)})`, pct(k.quality, 2)],
    ["OEE", "доступность × производительность × качество", pct(k.oee, 2)],
    ["Теоретический максимум", `${num(t.planned_minutes * 60)} с / ${fmtMin(o.ideal_piece_s)} с`, `${num(o.theoretical_max)} изд.`],
    ["Проверка OEE", `годные / теор. максимум = ${num(o.good)} / ${num(o.theoretical_max)}`, pct(o.good / o.theoretical_max, 2)],
    ["Недовыпуск", `план ${num(o.target_good)} − факт ${num(o.good)}`, `${num(o.shortfall)} изд.`],
  ];
  if (t.coverage != null && t.coverage < 0.999) rows.splice(3, 0, ["Покрытие данными", "(работа + остановки) / плановое время", pct(t.coverage)]);
  $("calcBody").innerHTML = `<table>${rows.map(([a, f, v]) => `<tr><td>${a}<div class="formula">${f}</div></td><td>${v}</td></tr>`).join("")}</table>
    <p class="hint">Минуты простоя берутся по границам STOP. Интервалы «нет связи» не считаются ни работой, ни простоем — они показаны отдельно как покрытие данными.</p>`;
}

/* ===================== карточка остановки ===================== */
function openStop(id) {
  const s = report?.stops.find((x) => x.record_id === id);
  if (!s) return;
  openStopId = id;
  fillDrawer(s, true);
  $("drawer").classList.remove("hidden"); $("drawerBackdrop").classList.remove("hidden");
  renderTimeline($("timeline"), report, true);
}
function closeDrawer() {
  openStopId = null;
  $("drawer").classList.add("hidden"); $("drawerBackdrop").classList.add("hidden");
  if (report) renderTimeline($("timeline"), report, true);
}
$("drawerClose").addEventListener("click", closeDrawer);
$("drawerBackdrop").addEventListener("click", closeDrawer);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });

function aiLine(p) {
  if (!p) return "";
  const cues = p.cues?.length ? ` · ключевые слова: ${p.cues.map(esc).join(", ")}` : "";
  return `ИИ: ${esc(p.label_ru.toLowerCase())}, ${Math.round(p.confidence * 100)}%${cues}`;
}

/* Карточка остановки. Исходные записи: сообщение станка — таблица messages (время внутри STOP),
 * заметка мастера — таблица notes (интервал пересекается со STOP), см. app/matching.py.
 * Вывод ИИ — таблица stop_analysis (app/analysis.py), история решений — stop_decisions. */
async function fillDrawer(s, resetChoice) {
  $("dTime").textContent = `${hhmm(s.start)} – ${hhmm(s.end)}`;
  $("dMinutes").textContent = fmtMin(s.minutes);
  const details = s.ai ? JSON.parse(s.ai.details_json) : {};
  $("dMessage").innerHTML = s.messages.length
    ? s.messages.map((m) => `${esc(m.message)}<span class="meta">${hhmm(m.time)}:${m.time.slice(17, 19)} · ${esc(m.record_id)}</span>`).join("")
    : '<span class="hint">Сообщения станка нет</span>';
  $("dNote").innerHTML = s.notes.length
    ? s.notes.map((n) => `${esc(n.comment)}<span class="meta">${hhmm(n.start)}–${hhmm(n.end)} · ${esc(n.record_id)}</span>`).join("")
    : '<span class="hint">Заметки мастера нет</span>';
  $("dMsgAi").innerHTML = aiLine(details.machine);
  $("dNoteAi").innerHTML = aiLine(details.master);

  if (s.ai) {
    const conflict = s.ai.needs_clarification;
    $("dAi").className = "ai-box" + (conflict ? " conflict" : "");
    const alt = details.alternative ? ` Альтернатива: ${CAT[details.alternative].label.toLowerCase()}.` : "";
    $("dAi").innerHTML = `<b>${conflict ? "⚠ Нужно уточнить причину" : "Вероятная причина: " + CAT[s.ai.category].label}</b>
      ${conflict ? `Подсказка ИИ: ${CAT[s.ai.category].label.toLowerCase()}.${alt} ` : ""}
      ${esc(s.ai.explanation.split(" Станок:")[0].split(" Мастер:")[0])}
      <div class="hint">Уверенность: ${Math.round(s.ai.confidence * 100)}%</div>`;
  } else {
    $("dAi").className = "ai-box"; $("dAi").textContent = "Анализ ещё не выполнен.";
  }

  if (resetChoice) { chosenCat = s.category !== "unclassified" ? s.category : s.ai?.category; $("dComment").value = ""; $("dSaved").textContent = ""; }
  renderCatButtons(s);
  const hist = await api(`/api/stops/${encodeURIComponent(s.record_id)}/decisions`);
  $("dHistory").innerHTML = hist.length
    ? hist.map((h) => `<li>${new Date(h.decided_at).toLocaleString("ru-RU")} — ${esc(h.decided_by)}: <b>${esc(CAT[h.category].label)}</b>${h.comment ? " · " + esc(h.comment) : ""}</li>`).join("")
    : "<li>Решений ещё не было — действует вывод ИИ.</li>";
}

function renderCatButtons(s) {
  $("dCats").innerHTML = ["breakdown", "changeover", "material", "other"].map((c) => `
    <button class="cat-btn ${c === chosenCat ? "active" : ""}" style="--dot:${CAT[c].color}" data-cat="${c}">
      ${CAT[c].label}${s.ai?.category === c ? " · ИИ" : ""}<small>${CAT[c].hint}</small></button>`).join("");
  $("dCats").querySelectorAll(".cat-btn").forEach((b) => b.addEventListener("click", () => { chosenCat = b.dataset.cat; renderCatButtons(s); }));
  const confirming = s.decision ? chosenCat === s.decision.category : chosenCat === s.ai?.category;
  $("dSave").textContent = confirming && !s.decision ? "Подтвердить причину" : "Сохранить решение";
}

$("dSave").addEventListener("click", async () => {
  if (!openStopId || !chosenCat) return;
  $("dSave").disabled = true;
  try {
    report = await api(`/api/stops/${encodeURIComponent(openStopId)}/decision`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category: chosenCat, comment: $("dComment").value || null }),
    });
    renderShift(report);
    const s = report.stops.find((x) => x.record_id === openStopId);
    $("dSaved").textContent = `Сохранено. ${fmtMin(s.minutes)} мин отнесены к «${CAT[chosenCat].label}». OEE не меняется: ${pct(report.oee.oee)}.`;
  } catch (e) { $("dSaved").textContent = "Ошибка: " + e.message; }
  finally { $("dSave").disabled = false; }
});

/* ===================== живой поток ===================== */
let liveShift = null, evCount = 0, refreshTimer = null;
const es = new EventSource("/api/stream");
es.onmessage = (m) => {
  const p = JSON.parse(m.data);
  if (p.event) onLiveEvent(p.event);
  if (p.decision) scheduleRefresh(p.decision.shift_id);
};

function onLiveEvent(ev) {
  if (ev.type === "shift_start") { liveShift = ev.shift_id; evCount = 0; $("eventFeed").innerHTML = ""; loadShiftList(currentShift); }
  liveShift = liveShift || ev.shift_id;
  evCount++;
  $("evCount").textContent = `${evCount} событий`;
  const names = { shift_start: "старт смены", state: "состояние", cycle: "цикл", message: "сообщение", note: "заметка", quality: "сводка ОТК", shift_end: "конец смены" };
  const detail = ev.state ? ({ RUN: "работа", STOP: "ОСТАНОВКА", BREAK: "перерыв", NO_SIGNAL: "нет связи" }[ev.state])
    : ev.type === "cycle" ? `№${ev.cycle_no}, ${ev.duration_s} с, ${ev.produced} изд.`
    : ev.message || ev.comment || (ev.type === "quality" ? `выпуск ${ev.produced}, брак ${ev.rejected}` : "");
  const li = document.createElement("li");
  li.innerHTML = `<span class="t">${ev.time.slice(11, 19)}</span><span class="ty ty-${ev.type}">${names[ev.type]}</span><span>${esc(detail)}</span>`;
  const feed = $("eventFeed");
  feed.prepend(li);
  while (feed.children.length > 300) feed.lastChild.remove();
  scheduleRefresh(ev.shift_id);
  if (ev.type === "shift_end") $("emuStatus").textContent = "Смена воспроизведена.";
}

/* Перерисовка не чаще раза в 400 мс и только для смены, которой касается событие. */
const dirty = new Set();
function scheduleRefresh(shiftId) {
  dirty.add(shiftId);
  if (refreshTimer) return;
  refreshTimer = setTimeout(async () => {
    refreshTimer = null;
    const changed = new Set(dirty); dirty.clear();
    if (liveShift && changed.has(liveShift) && !$("tab-live").classList.contains("hidden")) {
      const r = await api("/api/shifts/" + encodeURIComponent(liveShift)).catch(() => null);
      if (r) renderLive(r);
    }
    if (currentShift && changed.has(currentShift) && !$("tab-shift").classList.contains("hidden")) loadShift(currentShift);
    if (!$("tab-days").classList.contains("hidden")) loadDays();
  }, 400);
}

/* Живой поток: тот же отчёт по смене (GET /api/shifts/{id}), но для незавершённой смены
 * план и плановое время пересчитаны на прошедшее время, а качество — предварительное,
 * пока не пришла сводка ОТК (событие quality → таблица quality). */
function renderLive(r) {
  $("liveTitle").textContent = `${r.shift.shift_id} · ${r.shift.machine_id}`;
  $("liveClock").textContent = r.in_progress ? `время станка ${hhmm(r.as_of)}` : "смена завершена";
  const k = r.oee, o = r.output;
  $("liveKpis").innerHTML = [
    ["OEE", pct(k.oee)], ["Доступность", pct(k.availability)], ["Произв.", pct(k.performance)],
    ["Качество", r.quality_final ? pct(k.quality) : "ждём ОТК"],
    ["Выпуск", num(o.produced)], ["Годные", num(o.good)], ["План к моменту", num(o.target_good)],
    ["Простой", fmtMin(r.time.stop_minutes) + " мин"],
  ].map(([a, b]) => `<div><span>${a}</span><b>${b}</b></div>`).join("");
  renderTimeline($("liveTimeline"), r, false);
}

$("emuStart").addEventListener("click", async () => {
  $("emuStart").disabled = true;
  try {
    const r = await api("/api/emulator/start", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_shift: $("emuShift").value, speed: +$("emuSpeed").value }) });
    liveShift = r.shift_id;
    $("emuStatus").textContent = `Эмулятор запущен: ${r.events} событий, смена ${r.shift_id}.`;
  } catch (e) { $("emuStatus").textContent = "Ошибка: " + e.message; }
  finally { setTimeout(() => ($("emuStart").disabled = false), 1500); }
});
$("openLive").addEventListener("click", () => { if (liveShift) { currentShift = liveShift; $("shiftSelect").value = liveShift; showTab("shift"); } });

/* ===================== импорт ===================== */
$("importForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const files = $("importFiles").files;
  if (!files.length) return;
  const fd = new FormData();
  [...files].forEach((f) => fd.append("files", f));
  $("importResult").textContent = "Загрузка…";
  try {
    const r = await api("/api/import", { method: "POST", body: fd });
    $("importResult").textContent =
      `Загружено строк: ${Object.entries(r.rows).map(([k, v]) => `${k} ${v}`).join(", ") || "0"}\n` +
      `Смены: ${r.shifts.join(", ") || "—"}\n` +
      (r.skipped.length ? `Пропущены файлы: ${r.skipped.join(", ")}\n` : "") +
      (r.errors.length ? `Ошибки:\n${r.errors.join("\n")}` : "Ошибок нет.");
    await loadShiftList(r.shifts[0]);
  } catch (err) { $("importResult").textContent = "Ошибка: " + err.message; }
});

loadShiftList();
