"use strict";
const TOKEN = document.querySelector("meta[name=token]").content;
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

let S = null;            // состояние программы
let SET = null;          // настройки
let view = "leads";
let events = [];
let lastEvent = 0;
const L = { items: [], total: 0, sel: new Set(), open: null, offset: 0 };
let dialogOpen = null;

// ------------------------------------------------------------------ связь
async function api(path, body) {
  const opt = { headers: { "X-Token": TOKEN } };
  if (body !== undefined) {
    opt.method = "POST";
    opt.headers["Content-Type"] = "application/json";
    opt.body = JSON.stringify(body);
  }
  let r;
  try { r = await fetch("/api/" + path, opt); }
  catch { throw new Error("Программа не отвечает. Запустите её заново."); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || "Ошибка " + r.status);
  return data;
}

function toast(text, bad = false) {
  const el = document.createElement("div");
  el.className = "toast" + (bad ? " bad" : "");
  el.textContent = text;
  $("#toasts").append(el);
  setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 250); }, bad ? 6000 : 3200);
}

async function run(btn, fn) {
  if (btn) btn.disabled = true;
  try { return await fn(); }
  catch (e) { toast(e.message, true); }
  finally { if (btn) btn.disabled = false; }
}

const fmtTime = (t) => {
  if (!t) return "";
  const d = new Date(t * 1000), now = new Date();
  const hm = d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  return d.toDateString() === now.toDateString() ? hm : d.toLocaleDateString("ru-RU", { day: "numeric", month: "short" }) + " " + hm;
};
const plural = (n, a, b, c) => { const m = n % 10, h = n % 100; return m === 1 && h !== 11 ? a : m >= 2 && m <= 4 && (h < 10 || h >= 20) ? b : c; };
const accName = (id) => { const a = (S?.accounts || []).find((x) => x.id === id); return a ? (a.me || a.title || a.phone) : ""; };

// ------------------------------------------------------------------ навигация
function show(v) {
  view = v;
  $$("nav button").forEach((b) => b.classList.toggle("on", b.dataset.view === v));
  $$(".view").forEach((s) => s.classList.toggle("on", s.id === "view-" + v));
  try { localStorage.setItem("view", v); } catch {}
  ({ calls: () => loadCall(), parse: loadRuns, leads: () => loadLeads(), dialogs: loadDialogs, outreach: loadOutreach, accounts: renderAccounts, settings: loadSettings }[v] || (() => {}))();
}
$$("nav button").forEach((b) => b.addEventListener("click", () => show(b.dataset.view)));

// ------------------------------------------------------------------ состояние
async function refresh() {
  try { S = await api("state"); } catch { $("#side-status").innerHTML = `<div><i class="dot bad"></i>Нет связи с программой</div>`; return; }
  const o = S.outreach, c = S.facets.counts;
  $("#nav-leads").textContent = S.facets.total || "";
  $("#nav-dialogs").textContent = S.need_you || "";
  $("#nav-outreach").textContent = o.on ? `${o.sent_today}/${o.limit}` : "";
  $("#nav-accounts").textContent = S.accounts.length || "";
  $("#nav-parse").textContent = S.parser.running ? "идёт" : "";
  $("#nav-calls").textContent = S.calls_due || "";
  const ready = S.accounts.filter((a) => a.state === "ready").length;
  $("#side-status").innerHTML = `
    <div><i class="dot ${ready ? "ok" : "warn"}"></i>Telegram: ${ready ? ready + " " + plural(ready, "аккаунт", "аккаунта", "аккаунтов") : "не подключён"}</div>
    <div><i class="dot ${S.ai ? "ok" : ""}"></i>Нейросеть: ${S.ai ? "подключена" : "нет, шаблон"}</div>
    <div><i class="dot ${o.on ? (o.in_hours ? "ok" : "warn") : ""}"></i>Рассылка: ${o.on ? (o.in_hours ? "идёт" : "ждёт " + o.hours) : "выключена"}</div>`;
  // обновить видимый экран без перерисовки форм
  if (view === "parse") renderParser();
  if (view === "outreach") renderOutreachStats();
  if (view === "accounts" && !document.activeElement?.closest("#accounts")) renderAccounts();
  if (!$("#f-status").options.length || $("#f-city").options.length - 1 !== S.facets.cities.length || $("#f-query").options.length - 1 !== S.facets.queries.length) fillFilters();
  void c;
}

async function pollEvents() {
  try {
    const ev = await api("events?after=" + lastEvent);
    if (ev.length) {
      events = events.concat(ev).slice(-300);
      lastEvent = ev[ev.length - 1].id;
      renderLogs();
    }
  } catch {}
}

function renderLogs() {
  const html = events.slice(-150).map((e) => `<div class="${e.level}"><time>${esc(fmtTime(e.at).slice(-5))}</time><span>${esc(e.text)}</span></div>`).join("") || `<div class="muted">Пока пусто.</div>`;
  $$("[data-log]").forEach((el) => {
    const stick = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
    el.innerHTML = html;
    if (stick) el.scrollTop = el.scrollHeight;
  });
}

// ------------------------------------------------------------------ сбор
async function loadRuns() {
  const f = $("#parse-form");
  if (!f.dataset.loaded) {
    SET = SET || await api("settings");
    f.source.value = SET.parse_source || "yandex";
    f.cities.value = SET.parse_cities || "";
    f.queries.value = SET.parse_queries || "";
    f.limit.value = SET.parse_limit || "";
    f.grid.checked = !!SET.parse_grid;
    f.no_site.checked = !!SET.parse_no_site;
    f.headless.checked = SET.parse_headless !== false;
    f.dataset.loaded = "1";
  }
  renderParser();
  const runs = await api("runs").catch(() => []);
  $("#runs").innerHTML = runs.length ? `<thead><tr><th>Когда</th><th>Города</th><th>Рубрики</th><th class="num">Новых</th><th class="num">Повторов</th><th>Итог</th></tr></thead><tbody>` +
    runs.map((r) => `<tr><td>${esc(fmtTime(r.started_at))}</td><td>${esc(r.cities)}</td><td>${esc(r.queries)}</td><td class="num">${r.added ?? "—"}</td><td class="num">${r.dup ?? "—"}</td><td>${esc(r.result || (r.finished_at ? "" : "идёт"))}</td></tr>`).join("") + "</tbody>"
    : `<tr><td class="empty">Сборов ещё не было.</td></tr>`;
}

let wasRunning = false;
function renderParser() {
  if (!S) return;
  const p = S.parser;
  $("#parse-start").hidden = p.running;
  $("#parse-stop").hidden = !p.running;
  $("#parse-progress").textContent = p.running ? `Идёт ${Math.floor(p.seconds / 60)} мин · новых ${p.added} · повторов ${p.dup}` : "";
  if (wasRunning && !p.running) loadRuns();
  wasRunning = p.running;
}

$("#parse-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  run($("#parse-start"), async () => {
    S.parser = await api("parse/start", { source: f.source.value, cities: f.cities.value, queries: f.queries.value.replace(/,/g, "\n"), limit: +f.limit.value || 0, grid: f.grid.checked, no_site: f.no_site.checked, headless: f.headless.checked });
    SET = null;
    renderParser();
    toast("Сбор начался. Новые лиды появятся в «Лидах».");
  });
});
$("#parse-stop").addEventListener("click", (e) => run(e.target, async () => { await api("parse/stop", {}); toast("Останавливаю — сохраню то, что уже нашёл."); }));

// ------------------------------------------------------------------ лиды
function fillFilters() {
  const st = S.statuses, c = S.facets.counts;
  const keep = (sel, html) => { const v = sel.value; sel.innerHTML = html; sel.value = v; };
  keep($("#f-status"), `<option value="">Все этапы</option>` + Object.entries(st).map(([k, v]) => `<option value="${k}">${esc(v)}${c[k] ? " · " + c[k] : ""}</option>`).join(""));
  keep($("#f-city"), `<option value="">Все города</option>` + S.facets.cities.map((x) => `<option>${esc(x)}</option>`).join(""));
  keep($("#f-query"), `<option value="">Все рубрики</option>` + S.facets.queries.map((x) => `<option>${esc(x)}</option>`).join(""));
  keep($("#bulk-status"), `<option value="">Сменить этап…</option>` + Object.entries(st).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join(""));
}

function leadQuery() {
  const p = new URLSearchParams({ q: $("#f-q").value, status: $("#f-status").value, city: $("#f-city").value, query: $("#f-query").value, site: $("#f-site").value, contact: $("#f-contact").value, hot: $("#f-hot").value, limit: 300, offset: L.offset });
  return "leads?" + p;
}

async function loadLeads(more = false) {
  L.offset = more ? L.items.length : 0;
  const r = await api(leadQuery()).catch((e) => { toast(e.message, true); return null; });
  if (!r) return;
  L.items = more ? L.items.concat(r.items) : r.items;
  L.total = r.total;
  if (!more) L.sel.clear();
  renderLeads();
}

const contactTags = (l) => {
  const t = [];
  if (l.tg_checked === 1) t.push(`<span class="tag ok">Telegram есть</span>`);
  else if (l.tg_checked === 0) t.push(`<span class="tag">нет в Telegram</span>`);
  else if (l.telegram) t.push(`<span class="tag">Telegram</span>`);
  if (l.whatsapp) t.push(`<span class="tag">WhatsApp</span>`);
  return t.join(" ");
};
const siteLabel = (l) => l.site_type === "нет" ? "нет сайта" : l.site_type === "визитка" ? "визитка" : "свой сайт";

function renderLeads() {
  $("#leads-total").textContent = L.total ? `· ${L.total}` : "";
  if (!L.items.length) {
    $("#leads").innerHTML = `<tr><td class="empty">${S?.facets.total ? "Ничего не нашлось. Измените фильтры." : "Лидов пока нет. Начните со «Сбора»."}</td></tr>`;
  } else {
    const all = L.items.every((l) => L.sel.has(l.id));
    $("#leads").innerHTML = `<thead><tr><th><input type="checkbox" id="sel-all" ${all ? "checked" : ""} aria-label="Выбрать все"></th><th>Компания</th><th>Телефон</th><th>Контакты</th><th>Сайт</th><th class="num">Рейтинг</th><th>Этап</th></tr></thead><tbody>` +
      L.items.map((l) => `<tr data-id="${l.id}" class="${L.open === l.id ? "sel" : ""}">
        <td><input type="checkbox" data-sel="${l.id}" ${L.sel.has(l.id) ? "checked" : ""} aria-label="Выбрать"></td>
        <td class="t"><b>${l.hot_score >= 70 ? `<span class="tag ok" title="Горячий лид: без сайта, недавно открылись">🔥 ${l.hot_score}</span> ` : ""}${esc(l.title)}</b><span>${esc(l.city)} · ${esc(l.query)}${l.next_step ? " · " + esc(l.next_step) : ""}</span></td>
        <td class="c">${esc(l.phone)}</td><td>${contactTags(l)}</td><td class="c">${siteLabel(l)}</td>
        <td class="num c">${l.rating ? String(l.rating).replace(".", ",") + ` <span class="muted">(${l.rating_count || 0})</span>` : "—"}</td>
        <td><span class="chip ${l.status}">${esc(S.statuses[l.status] || l.status)}</span></td></tr>`).join("") + "</tbody>";
  }
  $("#leads-more").hidden = L.items.length >= L.total;
  renderBulk();
}

function renderBulk() {
  $("#bulk").hidden = !L.sel.size;
  $("#bulk-n").textContent = `Выбрано: ${L.sel.size}`;
}

$("#leads").addEventListener("click", (e) => {
  const cb = e.target.closest("input[type=checkbox]");
  if (cb) {
    if (cb.id === "sel-all") L.items.forEach((l) => cb.checked ? L.sel.add(l.id) : L.sel.delete(l.id));
    else cb.checked ? L.sel.add(+cb.dataset.sel) : L.sel.delete(+cb.dataset.sel);
    if (cb.id === "sel-all") renderLeads(); else renderBulk();
    return;
  }
  const tr = e.target.closest("tr[data-id]");
  if (tr) openLead(+tr.dataset.id);
});
$("#leads-more").addEventListener("click", () => loadLeads(true));
let qTimer;
$("#f-q").addEventListener("input", () => { clearTimeout(qTimer); qTimer = setTimeout(() => loadLeads(), 250); });
["#f-status", "#f-city", "#f-query", "#f-site", "#f-contact", "#f-hot"].forEach((s) => $(s).addEventListener("change", () => loadLeads()));

$("#bulk").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-bulk]");
  if (!b) return;
  const ids = [...L.sel];
  if (b.dataset.bulk === "clear") { L.sel.clear(); renderLeads(); return; }
  run(b, async () => {
    const r = await api("bulk", { action: b.dataset.bulk, ids });
    toast(b.dataset.bulk === "queue"
      ? (r.n ? `В очереди: ${r.n}. Уйдут по расписанию рассылки.` : "Эти лиды уже в работе — в очередь не добавлены.")
      : `Проверяю ${r.n} ${plural(r.n, "номер", "номера", "номеров")} — по одному, чтобы Telegram не ограничил.`);
    loadLeads(); refresh();
  });
});
$("#bulk-status").addEventListener("change", (e) => {
  if (!e.target.value) return;
  run(null, async () => { await api("bulk", { action: "status", status: e.target.value, ids: [...L.sel] }); e.target.value = ""; loadLeads(); refresh(); });
});

async function openLead(id) {
  L.open = id;
  $$("#leads tr.sel").forEach((t) => t.classList.remove("sel"));
  $(`#leads tr[data-id="${id}"]`)?.classList.add("sel");
  const panel = $("#lead-panel");
  panel.hidden = false;
  await renderLeadPanel(panel, id, () => { panel.hidden = true; L.open = null; $$("#leads tr.sel").forEach((t) => t.classList.remove("sel")); });
}

// Карточка клиента: общая для «Лидов» и «Диалогов»
async function renderLeadPanel(panel, id, onClose) {
  let d;
  try { d = await api("lead/" + id); } catch (e) { toast(e.message, true); return; }
  const l = d.lead;
  const links = [
    l.url && `<a href="${esc(l.url)}" target="_blank" rel="noopener">Яндекс Карты</a>`,
    l.site && `<a href="${esc(/^https?:/.test(l.site) ? l.site : "https://" + l.site)}" target="_blank" rel="noopener">${esc(l.site.replace(/^https?:\/\/(www\.)?/, "").slice(0, 40))}</a>`,
    l.telegram && `<a href="${esc(l.telegram)}" target="_blank" rel="noopener">Telegram</a>`,
  ].filter(Boolean).join(" · ");
  const acc = l.account_id ? accName(l.account_id) : "";
  panel.innerHTML = `
    <div class="p-head">
      ${onClose ? `<button class="close" aria-label="Закрыть">×</button>` : ""}
      <h2>${esc(l.title)}</h2>
      <div class="p-meta">
        <span>${esc(l.categories || l.query)} · ${esc(l.city)}</span>
        <span>${esc(l.address)}</span>
        <span>${esc(l.phone)}${l.other_phones ? ", " + esc(l.other_phones) : ""}${l.rating ? " · рейтинг " + String(l.rating).replace(".", ",") + " (" + (l.rating_count || 0) + ")" : ""}</span>
        <span>Сайт: ${esc(d.problem)}</span>
        ${links ? `<span>${links}</span>` : ""}
        ${l.tg_name ? `<span>В Telegram: ${esc(l.tg_name)}${acc ? " · пишем с " + esc(acc) : ""}</span>` : ""}
      </div>
    </div>
    <div class="p-body">
      <div class="p-fields">
        <label>Этап<select data-f="status">${Object.entries(S.statuses).map(([k, v]) => `<option value="${k}" ${k === l.status ? "selected" : ""}>${esc(v)}</option>`).join("")}</select></label>
        <label>Следующий шаг<input data-f="next_step" value="${esc(l.next_step)}" placeholder="Например: прислать макет"></label>
        <label class="full">Заметка<textarea data-f="note" rows="2">${esc(l.note)}</textarea></label>
      </div>
      <div class="chat">${d.messages.length ? d.messages.map((m) => `<div class="bubble ${m.direction}">${esc(m.text)}<small>${esc(fmtTime(m.at))}${m.direction === "out" ? " · " + esc(m.author || "") : ""}${m.account_id && m.account_id !== l.account_id ? " · " + esc(accName(m.account_id)) : ""}</small></div>`).join("") : `<div class="muted">Переписки ещё нет.</div>`}</div>
    </div>
    <div class="p-foot">
      <textarea data-draft placeholder="${d.messages.length ? "Ваш ответ" : "Первое сообщение. Пусто — рассылка напишет сама."}">${esc(l.draft)}</textarea>
      <div class="actions">
        <button class="primary" data-act="send">Отправить</button>
        <button class="ghost" data-act="draft">${S.ai ? "Написать нейросетью" : "Вставить шаблон"}</button>
        ${!l.sent_at && ["new", "skip", "no_tg"].includes(l.status) ? `<button class="ghost" data-act="queue">В очередь</button>` : ""}
        ${l.tg_checked == null ? `<button class="ghost" data-act="check">Проверить Telegram</button>` : ""}
      </div>
    </div>`;
  const chat = $(".p-body", panel);
  chat.scrollTop = chat.scrollHeight;
  $(".close", panel)?.addEventListener("click", onClose);
  const save = (field, value) => api("lead/" + id, { [field]: value }).then((nl) => { patchLead(nl); }).catch((e) => toast(e.message, true));
  $$("[data-f]", panel).forEach((el) => el.addEventListener("change", () => save(el.dataset.f, el.value)));
  const draft = $("[data-draft]", panel);
  draft.addEventListener("change", () => save("draft", draft.value));
  $$("[data-act]", panel).forEach((b) => b.addEventListener("click", () => run(b, async () => {
    const act = b.dataset.act;
    if (act === "send") {
      if (!draft.value.trim()) throw new Error("Напишите текст сообщения.");
      await api(`lead/${id}/send`, { text: draft.value });
      toast("Отправлено.");
    } else if (act === "draft") {
      b.textContent = "Пишу…";
      const r = await api(`lead/${id}/draft`, {});
      draft.value = r.draft;
      return;
    } else if (act === "queue") {
      await api("bulk", { action: "queue", ids: [id] });
      toast("В очереди на рассылку.");
    } else if (act === "check") {
      const r = await api(`lead/${id}/check`, {});
      toast(r.found ? "Telegram есть — можно писать." : (r.error || "В Telegram не найден."), !r.found);
    }
    await renderLeadPanel(panel, id, onClose);
    if (view === "leads") loadLeads(); else loadDialogs();
    refresh();
  })));
}

function patchLead(nl) {
  const i = L.items.findIndex((x) => x.id === nl.id);
  if (i >= 0) { L.items[i] = nl; renderLeads(); }
}

// ------------------------------------------------------------------ диалоги
async function loadDialogs() {
  const list = await api("dialogs").catch(() => []);
  const box = $("#dialogs");
  if (!list.length) {
    box.innerHTML = `<div class="empty">Переписок пока нет. Когда клиенты ответят, они появятся здесь.</div>`;
    return;
  }
  box.innerHTML = list.map((l) => `<button class="dlg ${dialogOpen === l.id ? "on" : ""}" data-id="${l.id}">
    <div class="dlg-top"><b>${esc(l.title)}</b><time>${esc(fmtTime(l.last_msg_at))}</time></div>
    <p>${l.last_dir === "out" ? "Вы: " : ""}${esc(l.last_text)}</p>
    <div class="dlg-tags"><span class="chip ${l.status}">${esc(S.statuses[l.status])}</span>${l.account_id ? `<span class="tag">${esc(accName(l.account_id))}</span>` : ""}${l.next_step ? `<span class="tag">${esc(l.next_step)}</span>` : ""}</div>
  </button>`).join("");
}
$("#dialogs").addEventListener("click", (e) => {
  const b = e.target.closest(".dlg");
  if (!b) return;
  dialogOpen = +b.dataset.id;
  $$(".dlg").forEach((x) => x.classList.toggle("on", x === b));
  renderLeadPanel($("#dialog-panel"), dialogOpen, null);
});

// ------------------------------------------------------------------ рассылка
async function loadOutreach() {
  SET = await api("settings");
  const f = $("#o-form");
  ["daily_limit", "hour_from", "hour_to", "pause_min", "pause_max", "autopilot_max", "followup_days", "cooldown_hours", "vk_daily_limit"].forEach((k) => f[k].value = SET[k]);
  f.followup_on.checked = !!SET.followup_on;
  f.vk_outreach_on.checked = !!SET.vk_outreach_on;
  f.autopilot.checked = !!SET.autopilot;
  f.autopilot.disabled = !S?.ai;
  f.notify_me.checked = !!SET.notify_me;
  renderOutreachStats();
  if (!$("#o-preview").textContent) preview();
}

function renderOutreachStats() {
  if (!S) return;
  const o = S.outreach;
  $("#o-on").checked = o.on;
  $("#o-on-text").textContent = o.on ? "Включена" : "Выключена";
  const ready = S.accounts.filter((a) => a.state === "ready" && a.enabled && a.role !== "check");
  let next = "выключена";
  if (o.on && !ready.length) next = "нет аккаунта";
  else if (o.on && !o.queued && !(o.followup_on && o.followups_due)) next = "очередь пуста";
  else if (o.on && !o.in_hours) next = (new Date().getHours() >= +o.hours.split(":")[0] ? "завтра " : "") + "с " + o.hours.split("–")[0];
  else if (o.on && o.sent_today >= o.limit) next = "завтра";
  else if (o.on) next = o.next_in > 60 ? `через ${Math.round(o.next_in / 60)} мин` : "сейчас";
  $("#o-stats").innerHTML = `
    <div class="stat"><b>${o.sent_today} <span class="muted">из ${o.limit}</span></b><span>написали сегодня</span><div class="meter"><i></i></div></div>
    <div class="stat"><b>${o.queued}${o.followups_due ? ` <span class="muted">+ ${o.followups_due} дожим</span>` : ""}</b><span>в очереди</span></div>
    <div class="stat"><b>${esc(next)}</b><span>следующее сообщение</span></div>
    <div class="stat"><b>${S.need_you}</b><span>ждут вашего ответа</span></div>`;
  $("#o-stats .meter i").style.width = Math.min(100, (o.sent_today / Math.max(1, o.limit)) * 100) + "%";
}

$("#o-on").addEventListener("change", (e) => run(null, async () => {
  if (e.target.checked && !S.accounts.some((a) => a.state === "ready")) { e.target.checked = false; throw new Error("Сначала подключите аккаунт Telegram."); }
  S.outreach = await api("outreach", { outreach_on: e.target.checked });
  renderOutreachStats();
  toast(e.target.checked ? (S.outreach.queued ? "Рассылка включена." : "Рассылка включена. Добавьте лиды в очередь на экране «Лиды».") : "Рассылка выключена.");
}));
$("#o-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target, b = $("button[type=submit]", f);
  run(b, async () => {
    const data = Object.fromEntries(["daily_limit", "hour_from", "hour_to", "pause_min", "pause_max", "autopilot_max", "followup_days", "cooldown_hours", "vk_daily_limit"].map((k) => [k, +f[k].value]));
    data.followup_on = f.followup_on.checked;
    data.vk_outreach_on = f.vk_outreach_on.checked;
    data.autopilot = f.autopilot.checked;
    data.notify_me = f.notify_me.checked;
    if (data.hour_from >= data.hour_to) throw new Error("Время «до» должно быть позже, чем «с».");
    S.outreach = await api("outreach", data);
    renderOutreachStats();
    toast("Сохранено.");
  });
});
$("#o-now").addEventListener("click", (e) => run(e.target, async () => {
  e.target.textContent = "Отправляю…";
  try {
    const r = await api("outreach/now", {});
    S.outreach = r.info; renderOutreachStats();
    if (r.ok) toast(`Написали «${r.title}».`);
    else toast(`«${r.title}»: ${r.error || "не отправилось"}. Беру следующего — нажмите ещё раз.`, true);
  } finally { e.target.textContent = "Отправить следующее сейчас"; }
}));
function preview(btn) {
  run(btn, async () => {
    $("#o-preview").textContent = "Пишу…";
    const r = await api("ai/preview", {});
    $("#o-preview-for").textContent = "Для: " + r.lead;
    $("#o-preview").textContent = r.text;
  });
}
$("#o-preview-btn").addEventListener("click", (e) => preview(e.target));

// ------------------------------------------------------------------ обзвон
let callLead = null;
async function loadCall(id) {
  const r = await api("calls" + (id ? "?id=" + id : ""));
  callLead = r.lead;
  const c = r.counts;
  $("#c-stats").innerHTML = `
    <div class="stat"><b>${c.today}</b><span>звонков сегодня</span></div>
    <div class="stat"><b>${c.interested_today}</b><span>интересно сегодня</span></div>
    <div class="stat"><b>${c.due}</b><span>пора перезвонить</span></div>
    <div class="stat"><b>${c.left}</b><span>осталось номеров</span></div>`;
  $("#c-later").innerHTML = c.later.map((l) => `<div><time>${new Date(l.call_at * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })}</time><a href="#" data-call="${l.id}">${esc(l.title)}</a></div>`).join("") || `<div class="muted">Никого.</div>`;
  $$("#c-side button").forEach((b) => (b.disabled = !callLead));
  if (!callLead) {
    $("#c-card").innerHTML = `<div class="empty">Звонить некому — все номера обработаны. Соберите новых в «Сборе».</div>`;
    $("#c-script").textContent = "";
    return;
  }
  const [title, ...rest] = r.card.split("\n");
  const phones = (callLead.phone ? [callLead.phone] : []).concat((callLead.other_phones || "").split(/[;,]/).map((x) => x.trim()).filter(Boolean));
  $("#c-card").innerHTML = `<h2>${esc(title.replace("📞 ", ""))}</h2>
    <p class="muted pre">${esc(rest.filter((x) => !x.startsWith("Телефон:")).join("\n").trim())}</p>
    <div class="phones">${[...new Set(phones)].map((p) => `<a class="phone" href="tel:${esc(p.replace(/[^+\d]/g, ""))}">${esc(p)}</a>`).join("")}</div>`;
  $("#c-script").textContent = r.script;
  $("#c-note").value = "";
}
$("#c-side").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-r], button[data-later]");
  if (!b || !callLead) return;
  run(b, async () => {
    await api("calls", { id: callLead.id, result: b.dataset.later ? "callback" : b.dataset.r, later: b.dataset.later || "", note: $("#c-note").value });
    toast(`«${callLead.title}»: ${b.textContent.trim()}`);
    await loadCall();
  });
});
$("#c-later").addEventListener("click", (e) => {
  const a = e.target.closest("[data-call]");
  if (!a) return;
  e.preventDefault();
  loadCall(a.dataset.call);
});

// ------------------------------------------------------------------ аккаунты
const STATE_TEXT = { ready: "Подключён", starting: "Подключаюсь…", need_qr: "Ждёт QR-код: отсканируйте его в открывшемся окне", need_code: "Ждёт код из Telegram", need_password: "Нужен облачный пароль", off: "Не подключён", error: "Ошибка" };
const ROLE_TEXT = { both: "Рассылка и проверка", send: "Только рассылка", check: "Только проверка номеров" };
function fmtDur(sec) {
  const m = Math.ceil(sec / 60);
  if (m < 60) return `${m} мин`;
  const h = Math.floor(m / 60), rm = m % 60;
  return rm ? `${h} ч ${rm} мин` : `${h} ч`;
}
function fmtUntil(ts) {
  if (!ts) return "";
  return new Date(ts * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
}
function renderAccounts() {
  if (!S) return;
  const box = $("#accounts");
  box.innerHTML = S.accounts.map((a) => {
    let state = STATE_TEXT[a.state] || a.state;
    if (a.blocked) state = "Telegram запретил писать незнакомым — аккаунт отдыхает";
    else if (a.paused) state = `Пауза ещё ${fmtDur(a.paused)} (до ${fmtUntil(a.paused_until)})`;
    else if (a.phones_paused) state = `Поиск по номерам на паузе до ${fmtUntil(a.phones_until)}`;
    const dot = a.state === "ready" && !a.blocked && !a.paused ? "ok" : a.state === "error" || a.blocked ? "bad" : "warn";
    const eff = a.effective_limit ?? a.daily_limit;
    const warmNote = a.warmup && eff < a.daily_limit ? ` (прогрев: ${eff})` : "";
    const role = a.role || "both";
    return `<div class="acc" data-id="${a.id}">
      <div class="acc-top"><b>${esc(a.me || a.phone || "Аккаунт")}</b>
        <label class="switch" title="Использовать этот аккаунт"><input type="checkbox" data-a="enabled" ${a.enabled ? "checked" : ""}><span></span></label></div>
      <div class="acc-state"><i class="dot ${dot}"></i>${esc(state)}${a.error ? " — " + esc(a.error) : ""}</div>
      ${a.state === "need_code" ? `<form class="row" data-form="code"><label class="grow">Код из Telegram<input name="v" inputmode="numeric" autocomplete="one-time-code" autofocus></label><button class="primary">Войти</button></form><button class="link" data-a="resend">Прислать код ещё раз</button>` : ""}
      ${a.state === "need_password" ? `<form class="row" data-form="password"><label class="grow">Облачный пароль (двухэтапная защита)<input name="v" type="password" autocomplete="current-password"></label><button class="primary">Войти</button></form>` : ""}
      <div class="row">
        <label class="grow">Роль<select data-a="role">${Object.entries(ROLE_TEXT).map(([k, v]) => `<option value="${k}" ${k === role ? "selected" : ""}>${esc(v)}</option>`).join("")}</select></label>
        <label>Сегодня<input value="${a.sent_today ?? 0} из ${eff}" disabled></label>
        <label>Лимит${esc(warmNote)}<input type="number" min="1" max="50" data-a="daily_limit" value="${a.daily_limit}"></label>
      </div>
      <label class="check"><input type="checkbox" data-a="warmup" ${a.warmup ? "checked" : ""}> Плавный прогрев (3 → 5 → 8 → 12 в день)</label>
      <div class="actions">${a.kind === "web" && (a.state === "off" || a.state === "error") ? `<button class="primary" data-a="qr">Подключить по QR-коду</button>` : ""}${a.blocked || a.paused || a.phones_paused ? `<button class="ghost" data-a="unblock">Снять паузу</button>` : ""}<button class="ghost danger" data-a="remove">Отключить</button></div>
    </div>`;
  }).join("") || "";
  const vk = S.vk || { state: "off" };
  const vkBox = $("#vk-acc-card");
  if (vkBox) {
    const vst = vk.paused ? `Пауза ещё ${fmtDur(vk.paused)} (до ${fmtUntil(vk.paused_until)})`
      : vk.state === "ready" ? `Подключён (${vk.me || "ВКонтакте"}) · отправлено сегодня: ${vk.sent_today ?? 0}`
      : vk.state === "need_login" ? "Ждёт вход — отсканируйте QR-код из Telegram-бота (или войдите в открывшемся окне)"
      : vk.state === "starting" ? "Подключаюсь…"
      : "Не подключён";
    const vdot = vk.state === "ready" && !vk.paused ? "ok" : vk.state === "error" ? "bad" : "warn";
    vkBox.innerHTML = `<h3>ВКонтакте (отправка сообщений)</h3>
      <div class="acc-state"><i class="dot ${vdot}"></i>${esc(vst)}${vk.error ? " — " + esc(vk.error) : ""}</div>
      <p class="hint">Программа пишет в ВК мастерам, у которых не нашёлся Telegram. На сервере QR-код входа придёт в ваш Telegram-бот.</p>
      <div class="actions">
        ${vk.state !== "ready" ? `<button class="primary" type="button" id="vk-login-btn">Подключить ВКонтакте</button>` : ""}
        ${vk.paused ? `<button class="ghost" type="button" id="vk-unblock-btn">Снять паузу ВК</button>` : ""}
      </div>`;
  }
}
$("#vk-acc-card")?.addEventListener("click", (e) => {
  const lb = e.target.closest("#vk-login-btn");
  if (lb) run(lb, async () => { await api("vk/login", {}); await refresh(); renderAccounts(); toast("Готовлю вход в ВК — QR-код придёт в Telegram-бот (или откроется окно)."); });
  const ub = e.target.closest("#vk-unblock-btn");
  if (ub) run(ub, async () => { await api("vk/unblock", {}); await refresh(); renderAccounts(); toast("Пауза ВК снята."); });
});
$("#accounts").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target, id = f.closest(".acc").dataset.id;
  run($("button", f), async () => {
    await api(`account/${id}/${f.dataset.form}`, { [f.dataset.form]: f.v.value.trim() });
    await refresh(); renderAccounts();
    const a = S.accounts.find((x) => x.id === +id);
    toast(a?.state === "ready" ? "Аккаунт подключён." : a?.state === "need_password" ? "Введите облачный пароль." : "Готово.");
  });
});
$("#accounts").addEventListener("change", (e) => {
  const el = e.target.closest("[data-a]");
  if (!el) return;
  const id = el.closest(".acc").dataset.id;
  const val = el.type === "checkbox" ? (el.checked ? 1 : 0) : el.tagName === "SELECT" ? el.value : +el.value;
  run(null, async () => {
    await api(`account/${id}/update`, { [el.dataset.a]: val });
    toast("Сохранено."); refresh();
  });
});
$("#accounts").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-a]");
  if (!b) return;
  const id = b.closest(".acc").dataset.id;
  if (b.dataset.a === "remove" && !confirm("Отключить аккаунт от программы? Переписки в Telegram останутся.")) return;
  run(b, async () => { await api(`account/${id}/${b.dataset.a}`, {}); await refresh(); renderAccounts(); });
});
$("#acc-add").addEventListener("submit", (e) => {
  e.preventDefault();
  run($("button", e.target), async () => {
    await api("accounts/add_web", {});
    await refresh(); renderAccounts();
    toast("Открываю окно с QR-кодом — отсканируйте его телефоном.");
  });
});

// ------------------------------------------------------------------ настройки
async function loadSettings() {
  SET = await api("settings");
  const f = $("#s-form");
  [...f.elements].forEach((el) => { if (el.name && el.name in SET) el.value = SET[el.name] ?? ""; });
}
$("#s-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  run($("button[type=submit]", f), async () => {
    const data = {};
    [...f.elements].forEach((el) => { if (el.name) data[el.name] = el.value.trim(); });
    if (data.tg_api_id && !/^\d+$/.test(data.tg_api_id)) throw new Error("api_id — это только цифры.");
    SET = await api("settings", data);
    toast("Настройки сохранены.");
    refresh();
  });
});
$("#ai-test").addEventListener("click", (e) => run(e.target, async () => {
  $("#ai-test-res").textContent = "Проверяю…";
  try {
    await api("settings", Object.fromEntries(["ai_base_url", "ai_model", "ai_key"].map((k) => [k, $("#s-form")[k].value.trim()])));
    const r = await api("ai/test", {});
    $("#ai-test-res").textContent = "Работает. Ответ: " + r.answer.slice(0, 60);
  } catch (err) { $("#ai-test-res").textContent = ""; throw err; }
  refresh();
}));
$("#d-export").addEventListener("click", (e) => run(e.target, async () => {
  const r = await api("export", { status: $("#f-status").value, search: $("#f-q").value, site: $("#f-site").value, contact: $("#f-contact").value, city: $("#f-city").value, query: $("#f-query").value });
  toast("Сохранил: " + r.path.split("\\").pop());
}));
$("#d-import").addEventListener("click", (e) => run(e.target, async () => {
  const r = await api("import", {});
  toast(`Загружено новых: ${r.added}, уже были: ${r.dup}.`);
  refresh();
}));
$("#d-open").addEventListener("click", (e) => run(e.target, () => api("open-data", {})));

// ------------------------------------------------------------------ старт
(async () => {
  await refresh();
  let v = "leads";
  try { v = localStorage.getItem("view") || v; } catch {}
  if (S && !S.accounts.length && !S.facets.total) v = "parse";
  show(v);
  await pollEvents();
  setInterval(refresh, 3000);
  setInterval(pollEvents, 2500);
  setInterval(() => { if (view === "dialogs") loadDialogs(); }, 8000);
})();
