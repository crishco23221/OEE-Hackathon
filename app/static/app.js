"use strict";
/*
 * Интерфейс мастера: экран смены, сводка по дням, карточка остановки, живой поток, загрузка CSV.
 * Без сборки и зависимостей - обычный JavaScript.
 *
 * Откуда берутся числа. Страница сама ничего не считает: все метрики приходят готовыми из API,
 * а API считает их из таблиц SQLite (схема - docs/DB_SCHEMA.md):
 *   GET /api/shifts/{id} → app/oee.py, функция compute()      - всё для экрана смены;
 *   GET /api/days        → app/reports.py, daily_summary()     - сводка по дням.
 * У каждого блока ниже в комментарии указано, из каких таблиц и по какой формуле пришло число.
 */

/* ===================== роль ===================== */
// Мастер: разбор смен и решения по остановкам, без пароля.
// Администратор: ещё загрузка CSV, эмулятор и повторный анализ ИИ, по паролю.
// Роль уходит на сервер в заголовке X-Role, ключ администратора после входа - в X-Admin-Token.
// Сервер сам проверяет ключ (app/main.py, _role): без него запрос считается запросом мастера.
// Ключ хранится до закрытия вкладки (sessionStorage), пароль в браузере не хранится.
let role = "master";
let adminToken = "";
let settings = { admin_password: false, piece_price_kzt: 300 };   // уточняется GET /api/settings
try {
  role = localStorage.getItem("oee-role") === "admin" ? "admin" : "master";
  adminToken = sessionStorage.getItem("oee-admin-token") || "";
} catch { /* приватный режим */ }

function applyRole() {
  document.body.classList.toggle("role-admin", role === "admin");
  document.body.classList.toggle("role-master", role === "master");
  document.getElementById("roleSelect").value = role;
}

/* ===================== потери: в изделиях или в тенге =====================
 * Сервер считает потери в изделиях (r.losses_pieces и т.д.). В тенге = изделия × цена годного изделия.
 * Цена по умолчанию - с сервера (OEE_PIECE_PRICE_KZT), на экране её можно поменять: она запоминается
 * в браузере и уходит в отчёт Excel, где тенге тоже считаются формулой от ячейки «Цена изделия». */
let unit = "pcs", price = 0;
try {
  unit = localStorage.getItem("oee-unit") === "kzt" ? "kzt" : "pcs";
  price = Number(localStorage.getItem("oee-price")) || 0;
} catch { /* не страшно */ }
const piecePrice = () => price || settings.piece_price_kzt;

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
const pct = (x, d = 1) => (x == null ? "-" : (x * 100).toFixed(d).replace(".", ",") + " %");
const num = (x) => (x == null ? "-" : Math.round(x).toLocaleString("ru-RU"));
const fmtMin = (m) => (Math.round(m * 10) / 10).toString().replace(".", ",");
const hhmm = (iso) => iso.slice(11, 16);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const chip = (cat, src) =>
  `<span class="chip${cat === "unclassified" ? " attn" : ""}" style="--dot:${CAT[cat]?.color}">${esc(CAT[cat]?.label ?? cat)}</span>` +
  (src && SRC[src] ? `<span class="src-tag">${SRC[src]}</span>` : "");
const plural = (n, one, few, many) => {
  const m10 = n % 10, m100 = n % 100;
  return m10 === 1 && m100 !== 11 ? one : m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14) ? few : many;
};
// Деньги: «39 600», от миллиона - «14,26 млн». Без знака ₸ - его добавляют там, где нужно.
const tenge = (pcs) => {
  const v = pcs * piecePrice();
  return Math.abs(v) >= 1e6 ? Number((v / 1e6).toFixed(2)).toLocaleString("ru-RU") + " млн" : num(v);
};
const lossNum = (pcs) => (unit === "kzt" ? tenge(pcs) : num(pcs));                       // только число
const lossStr = (pcs) => (unit === "kzt" ? `${tenge(pcs)} ₸`
  : `${num(pcs)} ${plural(Math.round(pcs), "изделие", "изделия", "изделий")}`);           // число с единицей
const longDate =(iso) => new Date(iso.slice(0, 10) + "T00:00:00").toLocaleDateString("ru-RU", { day: "numeric", month: "long", year: "numeric" });
// Строки таблиц открываются и мышью, и с клавиатуры (Tab → Enter).
function clickableRows(container, handler) {
  container.querySelectorAll("tr.row").forEach((tr) => {
    tr.tabIndex = 0;
    tr.addEventListener("click", () => handler(tr.dataset.id));
    tr.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); handler(tr.dataset.id); } });
  });
}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}), "X-Role": role };
  if (adminToken) headers["X-Admin-Token"] = adminToken;
  const r = await fetch(path, { ...opts, headers });
  if (r.status === 403 && role === "admin") setRole("master", true);   // ключ устарел: пароль сменили
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  return r.json();
}

/* Режим табло для цеха (?tv=1): только табло, потери и хронология, крупно, для телевизора у станков.
 * Обновляется сам: события станка приходят потоком (SSE), плюс полный пересчёт раз в 30 секунд.
 * Без ?shift= показывает идущую сейчас смену из живого потока, а когда начинается новая - переключается на неё. */
const TV = new URLSearchParams(location.search).get("tv") === "1";
if (TV) document.body.classList.add("tv");

let report = null;        // текущий отчёт по смене
let currentShift = null;
let openStopId = null;
let chosenCat = null;

applyRole();
function setRole(next, dropToken = false) {
  role = next;
  if (dropToken) { adminToken = ""; try { sessionStorage.removeItem("oee-admin-token"); } catch { /* ок */ } }
  try { localStorage.setItem("oee-role", role); } catch { /* не страшно: роль просто не запомнится */ }
  applyRole();
  // мастер не видит вкладку загрузки - если она была открыта, возвращаемся к смене
  if (role === "master" && !$("tab-import").classList.contains("hidden")) showTab("shift");
}
$("roleSelect").addEventListener("change", (e) => {
  if (e.target.value === "admin" && settings.admin_password && !adminToken) {
    e.target.value = role;               // пока пароль не введён, роль не меняется
    openLogin();
  } else setRole(e.target.value);
});

/* Окно входа администратора: POST /api/login → ключ. Неверный пароль - сервер отвечает через секунду. */
function openLogin() {
  // Демо-режим: сервер присылает демо-пароль, подставляем его - проверяющему остаётся нажать «Войти».
  const demo = settings.demo_password || "";
  $("loginPassword").value = demo; $("loginError").textContent = "";
  $("loginDemo").innerHTML = demo ? `Демо-пароль для проверки: <b>${esc(demo)}</b> - уже подставлен.` : "";
  $("loginDemo").classList.toggle("hidden", !demo);
  $("loginDialog").showModal();
  $("loginPassword").focus();
}
$("loginCancel").addEventListener("click", () => $("loginDialog").close());
$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("loginSubmit").disabled = true; $("loginError").textContent = "";
  try {
    const r = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: $("loginPassword").value }) });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) { $("loginError").textContent = body.detail || "Не удалось войти"; $("loginPassword").select(); return; }
    adminToken = body.token;
    try { sessionStorage.setItem("oee-admin-token", adminToken); } catch { /* ключ живёт до перезагрузки */ }
    $("loginDialog").close();
    setRole("admin");
  } catch { $("loginError").textContent = "Нет связи с сервером"; }
  finally { $("loginSubmit").disabled = false; }
});

/* Переключатель «в изделиях / в тенге» - на табло смены и в сводке по дням, состояние общее. */
function renderUnitControls() {
  document.querySelectorAll(".unit-ctl").forEach((el) => {
    if (!el.dataset.ready) {
      el.dataset.ready = "1";
      el.innerHTML = `<div class="unit-switch" role="group" aria-label="Считать потери">
          <button type="button" data-unit="pcs">в изделиях</button><button type="button" data-unit="kzt">в тенге</button></div>
        <label class="unit-price">цена изделия <input type="number" min="1" max="1000000" step="10" inputmode="numeric"> ₸</label>`;
      el.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => setUnit(b.dataset.unit)));
      el.querySelector("input").addEventListener("change", (e) => setPrice(e.target.value));
    }
    el.classList.toggle("kzt", unit === "kzt");
    el.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.unit === unit)));
    const inp = el.querySelector("input");
    if (document.activeElement !== inp) inp.value = piecePrice();
  });
}
function rerenderMoney() {
  renderUnitControls();
  if (report) renderShift(report);
  if (lastDays) renderDayCards(lastDays);
  updateExportLink();
}
function setUnit(u) {
  unit = u;
  try { localStorage.setItem("oee-unit", unit); } catch { /* ок */ }
  rerenderMoney();
}
function setPrice(v) {
  const n = Math.round(Number(v));
  price = n >= 1 && n <= 1e6 ? n : 0;          // пусто или ерунда - вернуть цену по умолчанию
  try { price ? localStorage.setItem("oee-price", String(price)) : localStorage.removeItem("oee-price"); } catch { /* ок */ }
  rerenderMoney();
}
function updateExportLink() {
  if (currentShift) $("exportShift").href = "/api/shifts/" + encodeURIComponent(currentShift) + "/export.xlsx?price_kzt=" + piecePrice();
}

/* Настройки сервера: нужен ли пароль, цена изделия и какую роль сервер на самом деле признаёт. */
async function loadSettings() {
  try { settings = await api("/api/settings"); } catch { return; }
  if (settings.admin_password) $("roleSelect").querySelector('option[value="admin"]').textContent = "Администратор (пароль)";
  if (role === "admin" && settings.role !== "admin") setRole("master", true);
  $("demoReset").classList.toggle("hidden", !settings.demo);
}

/* Сброс демо (POST /api/demo/reset, только в демо-режиме): сервер стирает решения мастера, живые
 * смены и загруженные файлы и заново загружает выданные CSV - сценарий проверки начинается с чистого листа. */
$("demoReset").addEventListener("click", async () => {
  if (!confirm("Вернуть демо к исходным данным? Решения мастера, живые смены и загруженные файлы будут удалены.")) return;
  $("demoReset").disabled = true;
  try {
    await api("/api/demo/reset", { method: "POST" });
    location.href = location.pathname + "?shift=S01";
  } catch (e) { alert("Не удалось сбросить: " + e.message); $("demoReset").disabled = false; }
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
 *   план / факт   = Σ shifts.target_good / Σ годных (quality.produced - quality.rejected);
 *   недовыпуск    = Σ недовыпусков смен (перевыполнение одного станка не прячет отставание другого);
 *   простой       = Σ минут STOP из states, по причинам - по stop_decisions, иначе по stop_analysis.
 */
let lastDays = null;      // последняя сводка по дням: перерисовать при смене изделий/тенге
const dayLabel = (d, opts) => new Date(d + "T00:00:00").toLocaleDateString("ru-RU", opts);

async function loadDays() {
  const machine = $("daysMachine").value;
  // Выгрузка в Excel (app/export.py): листы «По дням», «Смены», «Остановки» с тем же фильтром по станку.
  $("exportDays").href = "/api/export.xlsx" + (machine ? "?machine_id=" + encodeURIComponent(machine) : "");
  const r = await api("/api/days" + (machine ? "?machine_id=" + encodeURIComponent(machine) : ""));
  if ($("daysMachine").options.length === 1) {
    $("daysMachine").innerHTML += r.machines.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join("");
  }
  lastDays = r.days;
  renderDaysChart(r.days);
  renderDayCards(r.days);
}
$("daysMachine").addEventListener("change", loadDays);

function renderDaysChart(days) {
  if (!days.length) { $("daysChart").innerHTML = '<span class="hint">Нет смен</span>'; return; }
  // Заштрихованный столбец - день с неполными данными (терялась связь со станком).
  $("daysChart").innerHTML = days.map((d) => `
    <button class="dc-col${d.incomplete_data ? " partial" : ""}" data-date="${d.date}" title="Перейти к ${esc(dayLabel(d.date, { day: "numeric", month: "long" }))}${d.incomplete_data ? " - данные неполные" : ""}">
      <span class="dc-val">${d.oee == null ? "-" : Math.round(d.oee * 100) + "%"}</span>
      <span class="dc-bar" style="height:${(d.oee || 0) * 100}%"></span>
      <span class="dc-date">${esc(dayLabel(d.date, { day: "numeric", month: "short" }))}</span>
    </button>`).join("");
  $("daysChart").querySelectorAll(".dc-col").forEach((c) =>
    c.addEventListener("click", () => document.getElementById("day-" + c.dataset.date)?.scrollIntoView({ behavior: "smooth" })));
}

/* Итог периода для руководителя: Σ недовыпусков смен, в среднем на смену станка и в пересчёте на год
 * (2 смены в день × 250 рабочих дней = 500 смен на один станок). В тенге - по цене изделия. */
const SHIFTS_PER_YEAR = 500;
function renderDaysMoney(days) {
  const n = days.reduce((a, d) => a + d.shifts.length, 0);
  const total = days.reduce((a, d) => a + (d.shortfall || 0), 0);
  if (!n) { $("daysMoney").innerHTML = ""; return; }
  const perShift = total / n;
  $("daysMoney").innerHTML = `
    <div><span>Недовыпуск за период</span><b>${lossStr(total)}</b><small>${n} ${plural(n, "смена", "смены", "смен")}, ${days.length} ${plural(days.length, "день", "дня", "дней")}</small></div>
    <div><span>В среднем на смену станка</span><b>${lossStr(perShift)}</b><small>${unit === "kzt" ? `${num(perShift)} изд. × ${num(piecePrice())} ₸` : "план - годные"}</small></div>
    <div class="key"><span>Если так весь год, на один станок</span><b>${lossStr(perShift * SHIFTS_PER_YEAR)}</b><small>2 смены в день, 250 рабочих дней</small></div>`;
}

function renderDayCards(days) {
  renderDaysMoney(days);
  $("daysList").innerHTML = days.map((d) => {
    const total = Object.values(d.downtime).reduce((a, b) => a + b, 0) || 1;
    const stack = Object.entries(d.downtime).map(([c, m]) =>
      `<i style="width:${(m / total) * 100}%;background:${CAT[c]?.color}" title="${esc(CAT[c]?.label)}: ${fmtMin(m)} мин"></i>`).join("");
    const legend = Object.entries(d.downtime).map(([c, m]) =>
      `<span>${chip(c)} <b>${fmtMin(m)} мин</b></span>`).join("");
    const rows = d.shifts.map((s) => `
      <tr class="row" data-id="${esc(s.shift_id)}">
        <td><b>${esc(s.shift_id)}</b> · ${esc(s.machine_id)}<div class="hint">${esc(s.product)}, ${hhmm(s.start)}-${hhmm(s.end)}</div></td>
        <td class="num"><b>${pct(s.oee, 0)}</b></td>
        <td class="num hide-sm">${num(s.good)} / ${num(s.target_good)}</td>
        <td class="num">${s.shortfall ? `<span style="color:var(--bad)">-${lossNum(s.shortfall)}</span>` : "0"}</td>
        <td class="num hide-sm">${fmtMin(s.stop_minutes)} мин${s.pending_stops ? ` <span class="flag">уточнить: ${s.pending_stops}</span>` : ""}</td>
      </tr>`).join("");
    const dayName = dayLabel(d.date, { weekday: "long", day: "numeric", month: "long" });
    return `
    <section class="panel day-card" id="day-${d.date}">
      <div class="panel-head">
        <h2>${esc(dayName[0].toUpperCase() + dayName.slice(1))}</h2>
        <span class="hint">${d.shifts.length} ${plural(d.shifts.length, "смена", "смены", "смен")}</span>
      </div>
      ${d.incomplete_data ? '<div class="warn">В одной из смен терялась связь со станком - данные неполные.</div>' : ""}
      <div class="day-kpis">
        <div><span>OEE за день</span><b>${pct(d.oee)}</b></div>
        <div><span>План годных</span><b>${num(d.target_good)}</b></div>
        <div><span>Факт годных</span><b>${num(d.good)}</b></div>
        <div class="${d.shortfall ? "bad" : ""}"><span>Недовыпуск${unit === "kzt" ? ", ₸" : ""}</span><b>${d.shortfall ? "-" + lossNum(d.shortfall) : "0"}</b></div>
        <div><span>Простой</span><b>${fmtMin(d.stop_minutes)} мин</b></div>
      </div>
      <div class="src-label">Простой по причинам${d.pending_stops ? ` · <span class="flag">ждут уточнения: ${d.pending_stops}</span>` : ""}</div>
      <div class="stack">${stack}</div>
      <div class="stack-legend">${legend}</div>
      <table class="day-shifts">
        <thead><tr><th>Смена</th><th class="num">OEE</th><th class="num hide-sm">Годные / план</th><th class="num">Недовыпуск${unit === "kzt" ? ", ₸" : ""}</th><th class="num hide-sm">Простой</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </section>`;
  }).join("");
  clickableRows($("daysList"), (id) => {
    currentShift = id; $("shiftSelect").value = currentShift; showTab("shift"); window.scrollTo(0, 0);
  });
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
  if ($("shiftSelect").value !== id) $("shiftSelect").value = id;
  history.replaceState(null, "", "?" + (TV ? "tv=1&" : "") + "shift=" + encodeURIComponent(id));
  $("tvLink").href = location.pathname + "?tv=1&shift=" + encodeURIComponent(id);   // в той же теме оформления
  // Отчёт смены в Excel (app/export.py): итоги с формулами OEE, потери, остановки, медленные циклы.
  updateExportLink();
  report = await api("/api/shifts/" + encodeURIComponent(id));
  renderShift(report);
}

/* ===================== экран смены =====================
 * Данные: GET /api/shifts/{id} → app/oee.py, compute(). Поля ответа и их источники:
 *   r.time   - минуты по состояниям станка: Σ длительностей RUN / STOP / BREAK / NO_SIGNAL
 *              из таблицы states, обрезанных границами смены (shifts.start … shifts.end);
 *              planned_minutes = shifts.planned_seconds / 60 (перерыв уже вычтен).
 *   r.output - выпуск: produced и rejected из таблицы quality (сводка ОТК),
 *              good = produced - rejected, target_good = shifts.target_good,
 *              shortfall = max(0, target_good - good), ideal_piece_s = ideal_cycle_s / active_cavities.
 *   r.oee    - доступность, производительность, качество и OEE (формулы - в renderShift ниже).
 */
function renderShift(r) {
  const o = r.output, k = r.oee, t = r.time, sh = r.shift;
  $("warnings").innerHTML = r.warnings.map((w) => `<div class="warn">${esc(w)}</div>`).join("") +
    (r.in_progress ? `<div class="warn">Смена идёт: данные на ${hhmm(r.as_of)}, план пересчитан на прошедшее время.</div>` : "");

  $("shiftTitle").textContent = `Смена ${sh.shift_id}, станок ${sh.machine_id}`;
  $("shiftWhen").textContent = `${sh.product}, ${longDate(sh.start)}, ${hhmm(sh.start)}-${hhmm(sh.end)}`;

  // План / факт. План - shifts.target_good; факт - годные = quality.produced - quality.rejected;
  // недовыпуск = план - факт; «план выполнен на» = факт / план.
  $("kTarget").textContent = num(o.target_good);
  $("kGood").textContent = num(o.good);
  // Если план перевыполнен, вместо недовыпуска показываем, сколько сделано сверх плана.
  const surplus = o.good - o.target_good;
  $("kShortLabel").textContent = o.shortfall ? "Недовыпуск" : "Сверх плана";
  $("kShort").textContent = o.shortfall ? lossNum(o.shortfall) : (surplus > 0 ? "+" + lossNum(surplus) : "0");
  const shortPcs = o.shortfall || Math.max(0, surplus);
  $("kShortUnit").textContent = unit === "kzt"
    ? `тенге: ${num(shortPcs)} изд. × ${num(piecePrice())} ₸` : plural(Math.round(shortPcs), "изделие", "изделия", "изделий");
  $("kShort").parentElement.classList.toggle("met", !o.shortfall);
  $("kRejected").textContent = num(o.rejected);
  $("attainBar").style.width = Math.min(100, (o.plan_attainment || 0) * 100) + "%";
  $("attainText").textContent = `план выполнен на ${pct(o.plan_attainment)}`;

  // OEE и составляющие (S01: 88,89 % × 90 % × 95 % = 76 %):
  //   доступность        = RUN / (RUN + STOP)                         - states;
  //   производительность = выпуск × идеальное время изделия / RUN    - quality, shifts, states;
  //   качество           = годные / выпуск                            - quality;
  //   OEE                = доступность × производительность × качество.
  $("kOee").textContent = k.oee == null ? "-" : pct(k.oee, 0).replace(" ", " ");
  $("kA").textContent = pct(k.availability);
  $("kP").textContent = pct(k.performance);
  $("kQ").textContent = pct(k.quality);
  $("fA").textContent = `работа ${fmtMin(t.run_minutes)} из ${fmtMin(t.run_minutes + t.stop_minutes)} мин`;
  $("fP").textContent = `${num(o.produced)} изд. × ${fmtMin(o.ideal_piece_s)} с = ${fmtMin(o.produced * o.ideal_piece_s / 60)} из ${fmtMin(t.run_minutes)} мин работы`;
  $("fQ").textContent = `${num(o.good)} годных из ${num(o.produced)}`;

  renderLosses(r);
  renderWhatif(r);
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

/* «Куда ушёл выпуск» - лента от 0 до теоретического максимума, потери в изделиях
 * (r.losses_pieces, считает oee.compute):
 *   теоретический максимум = плановое время / идеальное время изделия   (S01: 27 000 с / 15 с = 1 800);
 *   остановки   = Σ STOP (states) / идеальное время изделия             (S01: 3 000 / 15 = 200),
 *                 по причинам - r.downtime_by_category[].pieces (поломка 120, ожидание сырья 80);
 *   нет данных  = (NO_SIGNAL + непокрытое журналом время) / идеальное время изделия;
 *   медленные циклы = RUN / идеальное время изделия - выпуск             (S01: 1 600 - 1 440 = 160);
 *   брак        = quality.rejected                                       (S01: 72).
 * Годные + все потери = теоретический максимум, поэтому лента всегда заполнена ровно до конца.
 */
function renderLosses(r) {
  const o = r.output, L = r.losses_pieces, max = o.theoretical_max || 1;
  const stopCats = r.downtime_by_category.filter((c) => c.pieces > 0);
  const parts = [
    { key: "good", name: "Годные", v: o.good, cls: "good", color: "var(--run)", why: `${pct(o.good / max, 0)} теоретического максимума` },
    { key: "quality", name: "Брак", v: L.quality, cls: "defect", color: "var(--stop)", why: "по сводке ОТК" },
    { key: "speed", name: "Медленные циклы", v: L.speed, cls: "slow", color: "#e39b8f",
      why: r.slow_cycles.count ? `${num(r.slow_cycles.count)} ${plural(r.slow_cycles.count, "цикл", "цикла", "циклов")} дольше ${r.shift.ideal_cycle_s} с` : "станок работал медленнее идеала" },
    { key: "no_data", name: "Нет данных", v: L.no_data, cls: "nodata", color: "#7e8a90",
      why: o.no_output_data ? "выпуск неизвестен: нет циклов и сводки ОТК" : "связь со станком терялась" },
    ...stopCats.map((c) => ({ key: "stop-" + c.category, name: "Остановки: " + c.label.toLowerCase(), v: c.pieces,
      cls: "", color: CAT[c.category]?.color, why: `${fmtMin(c.minutes)} мин простоя` })),
  ].filter((p) => p.v >= 0.5);

  // Водопад: первая строка - теоретический максимум, дальше каждая потеря отнимается от остатка
  // (остановки по причинам → нет данных → медленные циклы → брак), последняя строка - годные.
  // Полоса потери стоит там, где она «откусила» выпуск, поэтому видно, на каком шаге ушёл план.
  // Вертикальная линия - план смены (shifts.target_good). Сумма шагов = максимум - годные.
  const good = parts.find((p) => p.key === "good");
  const steps = [...parts.filter((p) => p.key.startsWith("stop-")),
    ...["no_data", "speed", "quality"].map((k) => parts.find((p) => p.key === k)).filter(Boolean)];
  const w = (v) => Math.max(0, Math.min(100, (v / max) * 100));
  const val = (v, sign) => `${sign}${lossNum(v)}${unit === "kzt" ? " ₸" : ""}`;
  let left = max;
  const rows = [{ name: "Максимум за плановое время", why: "если бы станок всё время работал с идеальным циклом",
    from: 0, to: max, cls: "max", color: "", value: val(max, "") }];
  for (const p of steps) {
    rows.push({ name: p.name, why: p.why, from: left - p.v, to: left, cls: p.cls, color: p.cls ? "" : p.color, value: val(p.v, "−") });
    left -= p.v;
  }
  if (good) rows.push({ name: "Годные", why: good.why, from: 0, to: o.good, cls: "good", color: "", value: val(o.good, ""), total: true });
  const plan = w(o.target_good);
  $("lossFall").innerHTML = rows.map((x) => `
    <div class="fall-row${x.total ? " total" : ""}">
      <div class="fall-name"><span>${esc(x.name)}</span><small>${esc(x.why)}</small></div>
      <div class="fall-track"><i class="${x.cls}" style="left:${w(x.from)}%;width:${Math.max(w(x.to) - w(x.from), 0.6)}%;${x.color ? "background:" + x.color : ""}"></i>
        <b class="fall-plan" style="left:${plan}%"></b>${x.total ? `<span class="fall-plan-label${plan > 70 ? " flip" : ""}" style="left:${plan}%">план ${num(o.target_good)}</span>` : ""}</div>
      <div class="fall-val">${x.value}</div>
    </div>`).join("");
  $("lossFall").setAttribute("aria-label", rows.map((x) => `${x.name} ${x.value}`).join(", ") + `; план ${num(o.target_good)}`);
  $("lossesHint").textContent = unit === "kzt"
    ? `в тенге, изделие по ${num(piecePrice())} ₸`
    : "в изделиях";
  renderRecurrence(r);

  $("insight").innerHTML = insightText(r, stopCats);
}

/* Повторяемость причин (r.recurrence ← app/recurrence.py): по всем сменам этого станка считаем
 * остановки с той же действующей причиной (решение мастера, иначе вывод ИИ) и их минуты из states.
 * Причина в 2+ сменах - системная, к ней приходит адресат: кому передать (механики, склад, технолог). */
function recurText(x) {
  return `${num(x.stops)} ${plural(x.stops, "остановка", "остановки", "остановок")} в ${x.shift_count} из ${x.total_shifts} смен станка (${x.shifts.join(", ")}), всего ${fmtMin(x.minutes)} мин`;
}

function renderRecurrence(r) {
  const list = (r.recurrence || []).filter((x) => x.repeats);
  $("recurrence").innerHTML = list.length ? `<div class="src-label">Повторяется на станке ${esc(r.shift.machine_id)}</div>` +
    list.map((x) => `<div class="recur-item"><i class="sw" style="background:${CAT[x.category]?.color}"></i>
      <div><b>${esc(x.label)}</b>: ${recurText(x)}.<div class="hint">Что делать: ${esc(x.action)}.</div></div></div>`).join("") : "";
}

/* ===================== что, если =====================
 * Данные: r.whatif ← app/whatif.py, build(). base - исходные числа модели, levers - рычаги потерь
 * (минуты остановок по причинам, доля устранённых замедлений и брака), routes - пути к плану.
 * Формулы те же, что на сервере (и что в OEE), только с «исправленными» исходными числами:
 *   работа' = работа + возвращённые минуты; P' = P + (1 - P) × s; брак' = брак × (1 - b);
 *   годные' = работа' × 60 / идеальное время изделия × P' × (1 - брак');  OEE' = работа' / (работа + остановки) × P' × (1 - брак').
 * Без изменений получаются ровно фактические числа (S01: 1 368 годных, OEE 76 %). */
let wi = null, wiShift = null, wiAmounts = {}, wiRoute = null;
let wiPendingRoute = new URLSearchParams(location.search).get("route");

function wiSimulate(a) {
  const b = wi.base;
  const stop = wi.levers.filter((lv) => lv.kind === "stop").reduce((sum, lv) => sum + (a[lv.id] || 0), 0);
  const run = b.run + stop;
  const p = b.p < 1 ? b.p + (1 - b.p) * (a.speed || 0) / 100 : b.p;
  const reject = b.reject * (1 - (a.quality || 0) / 100);
  return { good: run * 60 / b.piece_s * p * (1 - reject), oee: run / b.observed * p * (1 - reject) };
}

function wiStepText(lv, amount) {
  if (lv.kind === "stop") return amount >= lv.max ? `${lv.label.toLowerCase()} - убрать целиком (${fmtMin(lv.max)} мин)`
                                                  : `${lv.label.toLowerCase()} - сократить на ${fmtMin(amount)} мин`;
  if (lv.kind === "speed") return `медленные циклы - ускорить ${amount} %`;
  return `брак - снизить на ${amount} %`;
}

function renderWhatif(r) {
  wi = r.whatif;
  $("whatifPanel").classList.toggle("hidden", !wi || !wi.levers.length);
  if (!wi || !wi.levers.length) return;
  if (wiShift !== r.shift.shift_id) { wiAmounts = {}; wiRoute = null; wiShift = r.shift.shift_id; }

  $("wiLevers").innerHTML = wi.levers.map((lv) => {
    const color = lv.kind === "stop" ? CAT[lv.id.slice(5)]?.color : lv.kind === "speed" ? "#e39b8f" : "var(--stop)";
    const step = lv.kind === "stop" ? 1 : 5;
    const hint = lv.kind === "stop" ? `${fmtMin(lv.max)} мин простоя` : lv.hint;
    return `<label class="wi-lever">
      <span class="wi-name"><i class="sw" style="background:${color}"></i>${esc(lv.label)}<small>${esc(hint)} · до +${unit === "kzt" ? tenge(lv.gain) + " ₸" : num(lv.gain) + " изд."}</small></span>
      <input type="range" min="0" max="${lv.max}" step="${step}" value="${wiAmounts[lv.id] || 0}" data-id="${esc(lv.id)}" style="--c:${color}">
      <output data-for="${esc(lv.id)}"></output></label>`;
  }).join("");
  $("wiLevers").querySelectorAll("input").forEach((inp) => inp.addEventListener("input", () => {
    wiAmounts[inp.dataset.id] = Number(inp.value); wiRoute = null; updateWhatif();
  }));

  const byId = Object.fromEntries(wi.levers.map((lv) => [lv.id, lv]));
  let routes = "";
  if (wi.current_good >= wi.target) {
    routes = `<p class="wi-note">План выполнен. Ползунки покажут резерв: сколько ещё можно было выпустить.</p>`;
  } else if (!wi.reachable) {
    const ns = r.time.no_signal_minutes;
    routes = `<p class="wi-note attn">Даже без всех потерь план недостижим: максимум ${num(wi.best_good)} годных из ${num(wi.target)}.` +
      (ns ? ` ${fmtMin(ns)} мин станок был без связи - что происходило в это время, неизвестно; сначала нужно восстановить данные.` : "") + `</p>`;
  } else {
    routes = `<div class="wi-routes-head">${wi.routes.length > 1 ? "Пути" : "Путь"} к плану - нажмите, чтобы примерить:</div>` +
      wi.routes.map((rt, i) => `<button type="button" class="wi-route" data-i="${i}">
        <b>${esc(rt.title)}</b><span>${rt.steps.map((st) => esc(wiStepText(byId[st.id], st.amount))).join("; ")}</span></button>`).join("");
  }
  $("wiRoutes").innerHTML = routes;
  $("wiRoutes").querySelectorAll(".wi-route").forEach((btn) => btn.addEventListener("click", () => {
    const rt = wi.routes[Number(btn.dataset.i)];
    wiAmounts = Object.fromEntries(rt.steps.map((st) => [st.id, st.amount])); wiRoute = Number(btn.dataset.i);
    $("wiLevers").querySelectorAll("input").forEach((inp) => { inp.value = wiAmounts[inp.dataset.id] || 0; });
    updateWhatif();
  }));
  // Прямая ссылка ?route=1 сразу примеряет первый путь к плану (удобно для показа).
  const routeParam = wiPendingRoute;   // loadShift уже переписал адрес, поэтому параметр запомнен при загрузке
  wiPendingRoute = null;
  const btn = routeParam && $("wiRoutes").querySelector(`.wi-route[data-i="${Number(routeParam) - 1}"]`);
  if (btn) { btn.click(); return; }
  updateWhatif();
}

function updateWhatif() {
  const base = wiSimulate({}), now = wiSimulate(wiAmounts);
  const gain = now.good - base.good, target = wi.target, max = wi.base.observed * 60 / wi.base.piece_s;
  const met = now.good >= target - 0.5, changed = gain >= 0.5;
  const diff = Math.round(now.good - target);
  $("wiResult").innerHTML = `
    <div class="wi-fig"><span class="k">Годных</span><b>${num(base.good)}${changed ? ` → <em>${num(now.good)}</em>` : ""}</b><small>план ${num(target)}</small></div>
    <div class="wi-fig"><span class="k">OEE</span><b>${pct(base.oee, 0)}${changed ? ` → <em>${pct(now.oee, 0)}</em>` : ""}</b><small>${changed ? `+${lossStr(gain)} за смену${unit === "kzt" ? `, ≈ ${tenge(gain * SHIFTS_PER_YEAR)} ₸ в год` : ""}` : "без изменений"}</small></div>
    <div class="wi-status ${met ? "met" : ""}">${met ? (diff > 0 ? `План выполнен, +${num(diff)} сверх` : "План выполнен") : `До плана не хватает ${num(-diff)}`}</div>
    <div class="wi-bar"><i style="width:${Math.min(100, base.good / max * 100)}%"></i><i class="add" style="width:${Math.min(100, gain / max * 100)}%"></i>
      <span style="left:${Math.min(100, target / max * 100)}%"></span></div>`;
  $("wiLevers").querySelectorAll("output").forEach((out) => {
    const lv = wi.levers.find((x) => x.id === out.dataset.for), v = wiAmounts[lv.id] || 0;
    out.textContent = !v ? "-" : lv.kind === "stop" ? `-${fmtMin(v)} мин` : `-${v} %`;
  });
  $("wiRoutes").querySelectorAll(".wi-route").forEach((b) => b.classList.toggle("active", Number(b.dataset.i) === wiRoute));
}
$("wiReset").addEventListener("click", () => {
  wiAmounts = {}; wiRoute = null;
  $("wiLevers").querySelectorAll("input").forEach((inp) => { inp.value = 0; });
  updateWhatif();
});

/* Одна-две фразы для мастера: что сильнее всего помешало плану и какая остановка самая дорогая.
 * «Закрыло бы недовыпуск»: изделия за время простоя × фактические производительность и качество
 * (если бы станок в это время работал так же, как в остальное время смены). */
function insightText(r, stopCats) {
  const o = r.output, L = r.losses_pieces, k = r.oee;
  if (o.no_output_data) return `<b>Нет данных о выпуске</b>: станок не передал ни одного цикла, сводки ОТК нет. ` +
    `Работа и остановки показаны по журналу состояний, а выпуск и OEE появятся, когда придут данные.`;
  const losses = [
    ["остановки", L.downtime], ["медленные циклы", L.speed], ["брак", L.quality], ["потеря связи", L.no_data],
  ].sort((a, b) => b[1] - a[1]);
  const [topName, topV] = losses[0];
  const pcsWord = (n) => `${num(n)} ${plural(Math.round(n), "изделие", "изделия", "изделий")}`;
  let text = o.shortfall
    ? `План не выполнен на <b>${pcsWord(o.shortfall)}${unit === "kzt" ? ` = ${tenge(o.shortfall)} ₸` : ""}</b>. `
    : `План выполнен: ${num(o.good)} годных при плане ${num(o.target_good)}. `;
  // Масштаб для руководителя: если такие смены повторяются, 2 смены в день × 250 рабочих дней = 500 смен в год.
  if (unit === "kzt" && o.shortfall) text += `Если так проходит каждая смена, это около <b>${tenge(o.shortfall * SHIFTS_PER_YEAR)} ₸ в год</b> (2 смены в день, 250 рабочих дней). `;
  if (topV >= 0.5) text += `Больше всего выпуска забрали <b>${topName} - ${lossStr(topV)}</b>`;
  if (topName === "остановки" && stopCats.length) {
    text += ` (${stopCats.map((c) => `${c.label.toLowerCase()} ${lossNum(c.pieces)}`).join(", ")}).`;
    const worst = [...r.stops].sort((a, b) => b.minutes - a.minutes)[0];
    if (worst) {
      const pcs = worst.minutes * 60 / o.ideal_piece_s;
      text += ` Самая дорогая остановка - ${hhmm(worst.start)}-${hhmm(worst.end)}: ${fmtMin(worst.minutes)} мин, это около ${unit === "kzt" ? tenge(pcs) + " ₸" : num(pcs) + " " + plural(Math.round(pcs), "изделия", "изделий", "изделий")}.`;
    }
    const recoverable = L.downtime * (k.performance || 0) * (k.quality || 0);
    if (o.shortfall && recoverable >= o.shortfall) text += " Без остановок план был бы выполнен.";
  } else if (topV >= 0.5) text += ".";
  const pending = r.stops.filter((s) => s.category === "unclassified").length;
  if (pending) text += ` <span class="flag">${pending} ${plural(pending, "остановка ждёт", "остановки ждут", "остановок ждут")} уточнения причины</span>`;
  return text;
}

/* Хронология: каждый отрезок - строка таблицы states (start, end, state); ширина - доля смены. */
function renderTimeline(el, r, interactive) {
  const s0 = Date.parse(r.shift.start), s1 = Date.parse(r.shift.end), span = s1 - s0;
  const segs = r.timeline.map((seg) => {
    const a = Math.max(0, Date.parse(seg.start) - s0), b = Math.min(span, Date.parse(seg.end) - s0);
    const title = `${hhmm(seg.start)}-${hhmm(seg.end)} · ${fmtMin(seg.seconds / 60)} мин`;
    const sel = seg.record_id === openStopId ? " selected" : "";
    return `<div class="seg st-${seg.state}${sel}" data-id="${esc(seg.record_id)}" title="${esc(title)}"
      style="left:${(a / span) * 100}%;width:${((b - a) / span) * 100}%"></div>`;
  }).join("");
  // Подписи - каждый целый час местного времени смены. Ночная смена переходит через полночь (23:00, 00:00, 01:00),
  // а смена, начатая не ровно в час (07:30), получает первую подпись в 08:00.
  let ticks = "";
  const h0 = Number(r.shift.start.slice(11, 13)), m0 = Number(r.shift.start.slice(14, 16));
  for (let t = s0 + ((60 - m0) % 60) * 60e3, i = 0; t <= s1; t += 3600e3, i++) {
    const lbl = (h0 + (m0 ? 1 : 0) + i) % 24;
    ticks += `<span class="tick${i % 2 ? " odd" : ""}" style="left:${((t - s0) / span) * 100}%">${String(lbl).padStart(2, "0")}:00</span>`;
  }
  el.style.overflow = "visible";
  el.innerHTML = segs + ticks;
  if (interactive) el.querySelectorAll(".seg.st-STOP").forEach((n) => n.addEventListener("click", () => openStop(n.dataset.id)));
}

/* Таблица остановок: строки states с state = 'STOP'. Минуты - по границам STOP (не по заметке).
 * Причина: последняя запись stop_decisions (решение мастера), если её нет - stop_analysis (вывод ИИ),
 * а если ИИ просит уточнить - «Требует уточнения». См. oee.effective_category(). */
function renderStops(r) {
  const total = r.stops.reduce((a, s) => a + s.minutes, 0);
  $("stopsTotal").textContent = r.stops.length
    ? `${r.stops.length} ${plural(r.stops.length, "остановка", "остановки", "остановок")}, ${fmtMin(total)} мин` : "";
  $("stopsBody").innerHTML = r.stops.map((s) => `
    <tr class="row" data-id="${esc(s.record_id)}">
      <td>${hhmm(s.start)}-${hhmm(s.end)}</td>
      <td class="num"><b>${fmtMin(s.minutes)}</b></td>
      <td>${chip(s.category, s.category_source)}</td>
      <td class="num"><span class="link">Разобрать</span></td>
    </tr>`).join("") || `<tr><td colspan="4" class="hint">Остановок не было</td></tr>`;
  clickableRows($("stopsBody"), openStop);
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

/* Длительность циклов: каждая палочка - строка таблицы cycles (end, duration_s).
 * Цикл замедленный, если duration_s > shifts.ideal_cycle_s × 1,05 (порог OEE_SLOW_CYCLE_FACTOR);
 * потерянное время = Σ (duration_s - ideal_cycle_s) по замедленным циклам. */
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
    return `<line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${H - 14}" y2="${y(d).toFixed(1)}" style="stroke:${slow ? "var(--stop)" : "var(--run)"}" stroke-width="1.2"/>`;
  }).join("");
  $("cycleChart").innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Длительность каждого цикла смены">
    ${bars}
    <line x1="0" x2="${W}" y1="${y(ideal)}" y2="${y(ideal)}" style="stroke:var(--ink)" stroke-dasharray="6 4" stroke-width="1"/>
    <text x="4" y="${y(ideal) - 5}" font-size="12" style="fill:var(--ink);stroke:var(--panel)" stroke-width="4" paint-order="stroke">идеальный цикл ${ideal} с</text></svg>`;
  $("slowSeries").innerHTML = sc.series.slice(0, 8).map((s) =>
    `<span class="chip" style="--dot:var(--c-breakdown)">циклы ${s.from_cycle}-${s.to_cycle}: ${s.count} шт. по ~${fmtMin(s.avg_cycle_s)} с, -${fmtMin(s.lost_s / 60)} мин</span>`).join("") +
    (sc.series.length > 8 ? `<span class="hint">и ещё ${sc.series.length - 8} серий</span>` : "");
}

/* «Как посчитан OEE»: те же формулы, что и выше, с подставленными числами смены - для проверки руками. */
function renderCalc(r) {
  const o = r.output, k = r.oee, t = r.time;
  const rows = [
    ["Длительность смены", "", `${fmtMin(t.shift_minutes)} мин`],
    ["Плановое время", `смена - перерыв ${fmtMin(t.break_minutes)} мин`, `${fmtMin(t.planned_minutes)} мин`],
    ["Время работы (RUN)", `плановое - остановки ${fmtMin(t.stop_minutes)} мин` + (t.no_signal_minutes ? ` - нет связи ${fmtMin(t.no_signal_minutes)} мин` : ""), `${fmtMin(t.run_minutes)} мин`],
    ["Доступность", `${fmtMin(t.run_minutes)} / ${fmtMin(t.run_minutes + t.stop_minutes)}`, pct(k.availability, 2)],
    ["Идеальное время на изделие", `цикл ${r.shift.ideal_cycle_s} с / ${r.shift.active_cavities} гнезда`, `${fmtMin(o.ideal_piece_s)} с`],
    ["Производительность", `${num(o.produced)} × ${fmtMin(o.ideal_piece_s)} с / ${num(t.run_minutes * 60)} с`, pct(k.performance, 2)],
    ["Качество", `${num(o.good)} / ${num(o.produced)} (брак ${num(o.rejected)})`, pct(k.quality, 2)],
    ["OEE", "доступность × производительность × качество", pct(k.oee, 2)],
    ["Теоретический максимум", `${num(t.planned_minutes * 60)} с / ${fmtMin(o.ideal_piece_s)} с`, `${num(o.theoretical_max)} изд.`],
    ["Проверка OEE", `годные / теор. максимум = ${num(o.good)} / ${num(o.theoretical_max)}`, pct(o.good / o.theoretical_max, 2)],
    ["Недовыпуск", `план ${num(o.target_good)} - факт ${num(o.good)}`, `${num(o.shortfall)} изд.`],
  ];
  if (unit === "kzt") rows.push(["Недовыпуск в тенге", `${num(o.shortfall)} изд. × ${num(piecePrice())} ₸ за изделие`, `${tenge(o.shortfall)} ₸`]);
  if (t.coverage != null && t.coverage < 0.999) rows.splice(3, 0, ["Покрытие данными", "(работа + остановки) / плановое время", pct(t.coverage)]);
  $("calcBody").innerHTML = `<table>${rows.map(([a, f, v]) => `<tr><td>${a}<div class="formula">${f}</div></td><td>${v}</td></tr>`).join("")}</table>
    <p class="hint">Минуты простоя берутся по границам STOP. Интервалы «нет связи» не считаются ни работой, ни простоем - они показаны отдельно как покрытие данными.</p>`;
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

/* Карточка остановки. Исходные записи: сообщение станка - таблица messages (время внутри STOP),
 * заметка мастера - таблица notes (интервал пересекается со STOP), см. app/matching.py.
 * Вывод ИИ - таблица stop_analysis (app/analysis.py), история решений - stop_decisions. */
async function fillDrawer(s, resetChoice) {
  $("dTime").textContent = `${hhmm(s.start)} - ${hhmm(s.end)}`;
  $("dMinutes").textContent = fmtMin(s.minutes);
  // Цена остановки в изделиях: минуты простоя / идеальное время изделия (как в ленте потерь).
  const lostPcs = report ? s.minutes * 60 / report.output.ideal_piece_s : 0;
  $("dPieces").textContent = !report ? "" : unit === "kzt"
    ? `≈ ${tenge(lostPcs)} ₸ (${num(lostPcs)} изд. недоделано)` : `≈ ${num(lostPcs)} изд. недоделано`;
  const details = s.ai ? JSON.parse(s.ai.details_json) : {};
  $("dMessage").innerHTML = s.messages.length
    ? s.messages.map((m) => `${esc(m.message)}<span class="meta">${hhmm(m.time)}:${m.time.slice(17, 19)} · ${esc(m.record_id)}</span>`).join("")
    : '<span class="hint">Сообщения станка нет</span>';
  $("dNote").innerHTML = s.notes.length
    ? s.notes.map((n) => `${esc(n.comment)}<span class="meta">${hhmm(n.start)}-${hhmm(n.end)} · ${esc(n.record_id)}` +
        (n.shared ? (n.primary ? " · заметка охватывает и соседнюю остановку" : " · заметка в основном о соседней остановке") : "") +
        `</span>`).join("")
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
  // Та же причина в других сменах станка - r.recurrence (app/recurrence.py)
  const rec = (report?.recurrence || []).find((x) => x.category === s.category && x.repeats);
  $("dRecur").innerHTML = rec ? `<b>Повторяется:</b> ${recurText(rec)}. ${esc(rec.action[0].toUpperCase() + rec.action.slice(1))}.` : "";
  $("dRecur").classList.toggle("hidden", !rec);

  if (resetChoice) { chosenCat = s.category !== "unclassified" ? s.category : s.ai?.category; $("dComment").value = ""; $("dSaved").textContent = ""; }
  renderCatButtons(s);
  const hist = await api(`/api/stops/${encodeURIComponent(s.record_id)}/decisions`);
  $("dHistory").innerHTML = hist.length
    ? hist.map((h) => `<li>${new Date(h.decided_at).toLocaleString("ru-RU")} - ${esc(h.decided_by)}: <b>${esc(CAT[h.category].label)}</b>${h.comment ? " · " + esc(h.comment) : ""}</li>`).join("")
    : "<li>Решений ещё не было - действует вывод ИИ.</li>";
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
  if (p.reset) { location.href = location.pathname + "?shift=S01"; return; }   // демо сброшено - данные другие
  if (p.event) onLiveEvent(p.event);
  if (p.decision) scheduleRefresh(p.decision.shift_id);
};

function onLiveEvent(ev) {
  if (ev.type === "shift_start") {
    liveShift = ev.shift_id; evCount = 0; $("eventFeed").innerHTML = "";
    // Табло без закреплённой смены переключается на новую идущую смену.
    loadShiftList(TV && !q.get("shift") ? ev.shift_id : currentShift);
  }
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
 * план и плановое время пересчитаны на прошедшее время, а качество - предварительное,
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
$("importFiles").addEventListener("change", () => {
  const n = $("importFiles").files.length;
  $("importPicked").textContent = n ? `${n} ${plural(n, "файл", "файла", "файлов")}: ${[...$("importFiles").files].map((f) => f.name).join(", ")}` : "Выбрать файлы";
});
$("importForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const files = $("importFiles").files;
  $("importResult").hidden = false;
  if (!files.length) { $("importResult").textContent = "Сначала выберите CSV-файлы."; return; }
  const fd = new FormData();
  [...files].forEach((f) => fd.append("files", f));
  $("importResult").textContent = "Загрузка…";
  try {
    const r = await api("/api/import", { method: "POST", body: fd });
    $("importResult").textContent =
      `Загружено строк: ${Object.entries(r.rows).map(([k, v]) => `${k} ${v}`).join(", ") || "0"}\n` +
      `Смены: ${r.shifts.join(", ") || "-"}\n` +
      (r.skipped.length ? `Пропущены файлы: ${r.skipped.join(", ")}\n` : "") +
      (r.errors.length ? `Ошибки:\n${r.errors.join("\n")}` : "Ошибок нет.");
    await loadShiftList(r.shifts[0]);
  } catch (err) { $("importResult").textContent = "Ошибка: " + err.message; }
});

// Прямые ссылки: ?shift=S04&stop=S04-D2 открывает карточку остановки, ?tab=days - сводку по дням.
// Параметры читаем до загрузки: loadShift переписывает адрес на ?shift=….
const q = new URLSearchParams(location.search);
loadSettings().then(() => { renderUnitControls(); return loadShiftList(); }).then(() => {
  if (q.get("tab") && document.querySelector(`.tab[data-tab="${q.get("tab")}"]`)) showTab(q.get("tab"));
  if (q.get("stop")) openStop(q.get("stop"));
});

if (TV) {
  const tick = () => {
    const now = new Date();
    $("tvClock").textContent = now.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" }) +
      (report ? ` · данные на ${report.in_progress ? hhmm(report.as_of) : "конец смены"}` : "");
  };
  tick(); setInterval(tick, 1000);
  setInterval(() => { if (currentShift) loadShift(currentShift); }, 30000);
  // Без ?shift= - показать последнюю живую смену, если она есть.
  if (!q.get("shift")) api("/api/shifts").then((list) => {
    const live = list.filter((s) => s.source === "live").sort((a, b) => b.start.localeCompare(a.start))[0];
    if (live) loadShift(live.shift_id);
  });
}
