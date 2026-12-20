// VOLUMED: сборка интерфейса, перетаскивание файлов, горячие клавиши, первичная загрузка.

import { S, on, emit, loadUi, saveUi, refreshMedia, loadPlans, select, toast, fail } from "./state.js";
import { h, clear, icon } from "./util.js";
import { mountSidebar } from "./sidebar.js";
import { mountFeed } from "./feed.js";
import { mountComposer } from "./composer.js";
import { mountInspector } from "./inspector.js";
import { openAddModal } from "./modals.js";

loadUi();

const app = document.getElementById("app");
const side = h("aside", { class: "side", "aria-label": "Библиотека" });
const thread = h("div", { class: "thread" });
const threadWrap = h("div", { class: "thread-wrap" }, thread);
const composer = h("div", { class: "composer-wrap" });
const scopeBox = h("div", { style: { position: "relative" } });
const topbar = h("div", { class: "topbar" });
const center = h("main", { class: "center" }, topbar, threadWrap, composer);
const insp = h("aside", { class: "insp", "aria-label": "Плеер и монтаж" });
const shell = h("div", { class: "shell" }, side, center, insp);
const dropOverlay = h("div", { class: "drop-overlay" }, h("div", {}, "Отпустите файл, чтобы добавить его в VOLUMED"));
app.append(shell, dropOverlay);

function layout() {
  shell.classList.toggle("side-off", S.sideOff);
  shell.classList.toggle("insp-off", S.inspOff);
  saveUi();
}

let topSig = "";
function renderTop() {
  const sig = JSON.stringify([S.scope, S.sideOff, S.inspOff, S.media.map((m) => [m.id, m.name])]);
  if (sig === topSig) return;                      // подсказка выбора области не должна закрываться от опроса библиотеки
  topSig = sig;
  let pop = null;
  const label = S.scope ? S.byId[S.scope]?.name || "Одно видео" : "Все видео";
  const btn = h("button", { class: "scope", "aria-haspopup": "listbox", title: "Где искать" }, icon("search", 15), h("span", { class: "trunc" }, label), icon("chevron", 14));
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (pop) { pop.remove(); pop = null; return; }
    const choose = (id) => { S.scope = id; saveUi(); emit("scope"); pop?.remove(); pop = null; };
    pop = h("div", { class: "popover", style: { top: "40px", left: "0" }, role: "listbox" },
      h("button", { class: "pop-item" + (!S.scope ? " on" : ""), role: "option", onClick: () => choose(null) }, icon("film", 15), "Все видео"),
      ...S.media.map((m) => h("button", { class: "pop-item" + (S.scope === m.id ? " on" : ""), role: "option", onClick: () => choose(m.id) }, icon("film", 15), h("span", { class: "trunc" }, m.name))));
    scopeBox.append(pop);
    const off = (ev) => { if (!pop?.contains(ev.target)) { pop?.remove(); pop = null; document.removeEventListener("click", off); } };
    setTimeout(() => document.addEventListener("click", off), 0);
  });
  clear(scopeBox, btn);
  clear(topbar,
    S.sideOff && h("button", { class: "btn btn-icon btn-ghost", title: "Показать библиотеку (Ctrl+B)", "aria-label": "Показать библиотеку", onClick: () => { S.sideOff = false; layout(); renderTop(); } }, icon("panel-l", 18)),
    scopeBox, h("div", { class: "grow" }),
    S.inspOff && h("button", { class: "btn btn-icon btn-ghost", title: "Показать плеер и монтаж", "aria-label": "Показать плеер и монтаж", onClick: () => { S.inspOff = false; layout(); renderTop(); } }, icon("panel-r", 18)),
    !S.sideOff && h("button", { class: "btn btn-icon btn-ghost", title: "Скрыть библиотеку (Ctrl+B)", "aria-label": "Скрыть библиотеку", onClick: () => { S.sideOff = true; layout(); renderTop(); } }, icon("panel-l", 18)));
}

mountSidebar(side);
mountFeed(thread, threadWrap);
mountComposer(composer);
mountInspector(insp);
layout(); renderTop();
on("media", renderTop); on("scope", renderTop); on("layout", () => { layout(); renderTop(); }); on("insp", () => { layout(); renderTop(); });

// ---- перетаскивание файлов в окно ----
let depth = 0;
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
window.addEventListener("dragenter", (e) => { if (!hasFiles(e)) return; e.preventDefault(); depth++; dropOverlay.classList.add("on"); });
window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
window.addEventListener("dragleave", (e) => { if (!hasFiles(e)) return; depth = Math.max(0, depth - 1); if (!depth) dropOverlay.classList.remove("on"); });
window.addEventListener("drop", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault(); depth = 0; dropOverlay.classList.remove("on");
  const paths = [...e.dataTransfer.files].map((f) => f.pywebviewFullPath || f.path).filter(Boolean);
  if (paths.length) openAddModal(paths);
  else toast("Этот режим окна не отдаёт путь к файлу. Нажмите «Добавить видео» и выберите файл или вставьте путь.", "err");
});

document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && (e.key === "b" || e.key === "B" || e.key === "и")) { e.preventDefault(); S.sideOff = !S.sideOff; layout(); renderTop(); }
});
window.addEventListener("unhandledrejection", (e) => { console.error(e.reason); if (e.reason?.name !== "AbortError") fail(e.reason); });

// ---- запуск ----
(async () => {
  await refreshMedia();
  try { await loadPlans(); } catch (e) { fail(e); }
  if (!S.sel && S.media.length) { select(S.scope || S.media[0].id); }
})();
