// Боковая панель: имя, добавление видео, библиотека, монтажи, состояние системы.

import { del, get, post } from "./api.js";
import { S, on, emit, select, fail, toast, openPlan, newPlan, loadPlans, saveUi } from "./state.js";
import { h, clear, icon, fmtDur, plural, meter } from "./util.js";
import { openAddModal, openSettings, confirmBox } from "./modals.js";

export function mountSidebar(root) {
  let filter = "", statusFilter = "all", sortBy = "updated_desc", queue = null;
  const list = h("div", { class: "side-scroll" });
  const queueBox = h("div");
  const sysBtn = h("button", { class: "sys", onClick: () => openSettings("general"), title: "Настройки, модели и состояние системы" }, h("b", {}, "Настройки и система"), h("span", {}, "загрузка…"));
  const search = h("input", { class: "input", placeholder: "Поиск по библиотеке", "aria-label": "Поиск по библиотеке", onInput: (e) => { filter = e.target.value.trim().toLowerCase(); render(); } });
  const statusSel = h("select", { class: "select input-sm", "aria-label": "Фильтр статуса", onChange: (e) => { statusFilter = e.target.value; render(); } },
    h("option", { value: "all" }, "Все видео"),
    h("option", { value: "active" }, "Активные"),
    h("option", { value: "archived" }, "Архив"),
    h("option", { value: "missing" }, "Нет файла"),
    h("option", { value: "stale" }, "Устарели"));
  const sortSel = h("select", { class: "select input-sm", "aria-label": "Сортировка", onChange: (e) => { sortBy = e.target.value; render(); } },
    h("option", { value: "updated_desc" }, "Свежие"),
    h("option", { value: "name_asc" }, "По имени"),
    h("option", { value: "duration_desc" }, "По длине"),
    h("option", { value: "size_desc" }, "По размеру"));

  clear(root,
    h("div", { class: "brand" },
      (() => { const s = document.createElementNS("http://www.w3.org/2000/svg", "svg"); s.setAttribute("viewBox", "0 0 32 32"); s.setAttribute("class", "brand-mark"); s.innerHTML = '<rect x="3" y="14" width="3.6" height="9" rx="1.8"/><rect x="9" y="8" width="3.6" height="20" rx="1.8"/><rect x="15" y="3" width="3.6" height="26" rx="1.8"/><rect x="21" y="10" width="3.6" height="14" rx="1.8"/><rect x="27" y="15" width="3.6" height="6" rx="1.8"/>'; return s; })(),
      h("span", { class: "brand-word" }, "VOLUMED")),
    h("div", { class: "side-actions" },
      h("button", { class: "btn btn-primary", onClick: () => openAddModal() }, icon("plus", 16), "Добавить видео"),
      h("div", { class: "side-search" }, icon("search", 15), search)),
    h("div", { class: "side-filters" }, statusSel, sortSel),
    queueBox,
    list,
    h("div", { class: "side-foot" }, sysBtn));

  function mediaItem(m) {
    const running = m.job && (m.job.status === "queued" || m.job.status === "running");
    const failed = m.job && (m.job.status === "done_with_errors" || m.job.status === "interrupted");
    const stage = running ? (m.job.stages.find((s) => s.status === "running")?.stage || "в очереди") : "";
    const el = h("div", { class: "item" + (S.sel === m.id ? " on" : ""), role: "button", tabindex: 0, title: m.path,
      onClick: () => select(m.id),
      onKeydown: (e) => { if (e.key === "Enter") select(m.id); } },
      h("div", { class: "thumb" + (m.thumb ? "" : " empty"), style: m.thumb ? { backgroundImage: `url(${m.thumb})` } : {} }, !m.thumb && icon("wave", 18)),
      h("div", { style: { minWidth: 0 } },
        h("div", { class: "name trunc" }, m.name),
        h("div", { class: "meta" },
          h("span", {}, fmtDur(m.duration)),
          running ? h("span", { class: "row", style: { gap: "6px", color: "var(--blue-hi)" } }, meter(), `${Math.round(m.job.progress * 100)}%`)
            : failed ? h("span", { style: { color: "var(--warn)" } }, "есть ошибки")
            : !m.exists ? h("span", { style: { color: "var(--err)" } }, "файл не найден")
            : m.shots ? h("span", {}, `${m.shots} ${plural(m.shots, "шот", "шота", "шотов")}`) : null)),
      h("div", { class: "acts" },
        h("button", { class: "btn btn-icon btn-sm btn-ghost", title: "Искать только в этом видео", "aria-label": "Искать только в этом видео",
          onClick: (e) => { e.stopPropagation(); S.scope = m.id; saveUi(); emit("scope"); } }, icon("search", 14))),
      running && h("div", { class: "bar", title: stage }, h("i", { style: { width: `${Math.max(4, m.job.progress * 100)}%` } })));
    return el;
  }

  function planItem(p) {
    return h("div", { class: "item" + (S.plan?.id === p.id ? " on" : ""), role: "button", tabindex: 0, style: { gridTemplateColumns: "34px 1fr auto" },
      onClick: () => openPlan(p.id).then(() => { S.insp = "plan"; S.inspOff = false; emit("insp"); }).catch(fail),
      onKeydown: (e) => { if (e.key === "Enter") e.currentTarget.click(); } },
      h("div", { class: "thumb empty", style: { width: "34px", height: "34px", borderRadius: "9px" } }, icon("scissors", 16)),
      h("div", { style: { minWidth: 0 } }, h("div", { class: "name trunc" }, p.name),
        h("div", { class: "meta" }, h("span", {}, `${p.clips} ${plural(p.clips, "клип", "клипа", "клипов")}`), p.duration ? h("span", {}, fmtDur(p.duration)) : null)),
      h("div", { class: "acts" }, h("button", { class: "btn btn-icon btn-sm btn-ghost btn-danger", title: "Удалить монтаж", "aria-label": "Удалить монтаж",
        onClick: async (e) => { e.stopPropagation(); if (!(await confirmBox(`Удалить монтаж «${p.name}»?`, "Файлы видео не пострадают.", "Удалить"))) return;
          try { await del(`/api/plans/${p.id}`); if (S.plan?.id === p.id) S.plan = null; await loadPlans(); emit("plan"); } catch (err) { fail(err); } } }, icon("trash", 14))));
  }

  function renderQueue() {
    if (!queue || (!queue.items?.length && !queue.paused)) { clear(queueBox); return; }
    const active = queue.items.find((x) => x.status === "running") || queue.items[0];
    clear(queueBox, h("div", { class: "queue-bar" },
      queue.paused ? icon("pause", 13) : meter(),
      h("span", { class: "grow trunc" }, queue.paused ? "Очередь на паузе" : `Очередь: ${queue.items.length}${active?.stage ? ` · ${active.stage}` : ""}`),
      h("button", { class: "btn btn-icon btn-sm btn-ghost", title: queue.paused ? "Продолжить" : "Пауза",
        onClick: async () => { try { await post(queue.paused ? "/api/queue/resume" : "/api/queue/pause", {}); await pollQueue(); } catch (e) { fail(e); } } }, icon(queue.paused ? "play" : "pause", 12)),
      active && h("button", { class: "btn btn-icon btn-sm btn-ghost btn-danger", title: "Отменить текущее задание",
        onClick: async () => { try { await post(`/api/queue/${active.job_id}/cancel`, {}); toast("Запрос на отмену отправлен"); await pollQueue(); } catch (e) { fail(e); } } }, icon("close", 12))));
  }

  async function pollQueue() {
    try { queue = await get("/api/queue"); renderQueue(); } catch { /* не критично */ }
  }

  let lastSig = "";
  function render() {
    let items = S.media.filter((m) => !filter || m.name.toLowerCase().includes(filter) || (m.notes || "").toLowerCase().includes(filter));
    if (statusFilter === "missing") items = items.filter((m) => !m.exists);
    else if (statusFilter === "stale") items = items.filter((m) => (m.stale_stages || []).length > 0);
    else if (statusFilter !== "all") items = items.filter((m) => (m.status || "active") === statusFilter);
    if (sortBy === "name_asc") items = [...items].sort((a, b) => a.name.localeCompare(b.name));
    else if (sortBy === "duration_desc") items = [...items].sort((a, b) => (b.duration || 0) - (a.duration || 0));
    else if (sortBy === "size_desc") items = [...items].sort((a, b) => (b.derived_bytes || 0) - (a.derived_bytes || 0));
    // перерисовываем только если изменилось то, что видно: опрос каждые 1,5 с иначе съедал бы щелчки
    const sig = JSON.stringify([items.map((m) => [m.id, m.name, m.shots, m.exists, m.status, (m.stale_stages || []).length, m.job && [m.job.status, Math.round(m.job.progress * 100)]]), S.plans.map((p) => [p.id, p.name, p.clips]), S.sel, S.scope, S.plan?.id, filter, statusFilter, sortBy]);
    if (sig === lastSig) return;
    lastSig = sig;
    clear(list,
      h("div", { class: "side-head" }, h("span", {}, "Библиотека"), S.scope && h("button", { class: "chip on", title: "Сбросить область поиска", onClick: () => { S.scope = null; saveUi(); emit("scope"); } }, "поиск только здесь ", icon("close", 11))),
      items.length ? items.map(mediaItem) : h("div", { class: "empty-note" }, S.media.length ? "Ничего не найдено." : "Пока пусто. Добавьте видео, и здесь появится его разбор."),
      h("div", { class: "side-head" }, h("span", {}, "Монтажи"),
        h("button", { class: "btn btn-icon btn-sm btn-ghost", title: "Новый монтаж", "aria-label": "Новый монтаж", onClick: async () => { try { await newPlan(""); S.insp = "plan"; S.inspOff = false; emit("insp"); } catch (e) { fail(e); } } }, icon("plus", 14))),
      S.plans.length ? S.plans.map(planItem) : h("div", { class: "empty-note" }, "Монтаж собирается из найденных моментов: нажмите «В монтаж» в любой карточке."));
  }

  async function sys() {
    try {
      S.system = await get("/api/system");
      const g = S.system.gpu;
      clear(sysBtn, h("b", {}, g ? g.name.replace("NVIDIA GeForce ", "") : "Видеокарта не найдена"),
        h("span", {}, g ? `свободно ${(g.vram_free / 2 ** 30).toFixed(1)} из ${(g.vram_total / 2 ** 30).toFixed(0)} ГБ · настройки` : "настройки и модели"));
    } catch { /* не критично */ }
  }

  on("media", () => { render(); pollQueue(); }); on("plans", render); on("plan", render); on("sel", render); on("scope", render);
  render(); sys(); pollQueue(); setInterval(sys, 30000); setInterval(pollQueue, 4000);
}
