// Окна: добавление видео, настройки и состояние системы, подтверждение.

import { get, post } from "./api.js";
import { S, emit, select, toast, fail, refreshMedia, saveUi } from "./state.js";
import { h, clear, icon, fmtBytes } from "./util.js";

function modal(build) {
  const back = h("div", { class: "modal-back", onMousedown: (e) => { if (e.target === back) close(); } });
  const close = () => { back.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", onKey);
  const box = h("div", { class: "modal", role: "dialog", "aria-modal": "true" });
  back.append(box);
  build(box, close);
  document.body.append(back);
  return close;
}

export function confirmBox(title, text, okLabel = "Подтвердить") {
  return new Promise((resolve) => {
    modal((box, close) => clear(box,
      h("h2", {}, title), text && h("p", { class: "lead" }, text),
      h("div", { class: "foot" },
        h("button", { class: "btn btn-ghost", onClick: () => { close(); resolve(false); } }, "Отмена"),
        h("button", { class: "btn btn-primary", onClick: () => { close(); resolve(true); }, autofocus: true }, okLabel))));
  });
}

export function openAddModal(initialPaths = []) {
  modal((box, close) => {
    const paths = h("textarea", { class: "input", rows: 4, style: { height: "auto", padding: "10px 12px", resize: "vertical" }, spellcheck: "false",
      placeholder: "Один путь на строку, например F:\\видео\\клип.mp4", "aria-label": "Пути к файлам" });
    paths.value = initialPaths.join("\n");
    const lang = h("select", { class: "select", "aria-label": "Язык речи" },
      h("option", { value: "auto" }, "Определить автоматически"), h("option", { value: "ru" }, "Русский"), h("option", { value: "en" }, "English"));
    const go = h("button", { class: "btn btn-primary" }, "Добавить");
    const refresh = () => { go.disabled = !paths.value.trim(); };
    paths.addEventListener("input", refresh); refresh();

    const pick = h("button", { class: "btn", onClick: async () => {
      try {
        const { paths: picked } = await post("/api/pick-files", {});
        if (picked.length) { paths.value = [paths.value.trim(), ...picked].filter(Boolean).join("\n"); refresh(); }
      } catch (e) { fail(e); }
    } }, icon("folder", 16), "Выбрать файлы…");

    go.addEventListener("click", async () => {
      const list = paths.value.split("\n").map((s) => s.trim()).filter(Boolean);
      go.disabled = true; go.textContent = "Добавляю…";
      let first = null, failed = 0;
      for (const p of list) {
        try {
          const r = await post("/api/media", { path: p, language: lang.value });
          first ||= r.media_id;
          toast(r.existed ? `«${r.item.name}» уже в библиотеке, анализ проверен` : `«${r.item.name}» добавлено, анализ начался`);
        } catch (e) { failed++; fail(e); }
      }
      await refreshMedia();
      if (first) { select(first); S.inspOff = false; emit("insp"); }
      if (!failed) close(); else { go.disabled = false; go.textContent = "Добавить"; }
    });

    clear(box,
      h("h2", {}, "Добавить видео"),
      h("p", { class: "lead" }, "Укажите файл или перетащите его в окно. Исходник не меняется: всё вычисленное лежит в папке данных VOLUMED."),
      h("div", { class: "row" }, pick, h("span", { class: "dim", style: { fontSize: "12.5px" } }, "или вставьте пути вручную")),
      paths,
      h("div", { class: "field" }, h("label", {}, "Язык речи"), lang),
      h("div", { class: "foot" }, h("button", { class: "btn btn-ghost", onClick: close }, "Отмена"), go));
    setTimeout(() => paths.focus(), 30);
  });
}

export async function openSettings() {
  modal((box, close) => {
    clear(box, h("h2", {}, "Система"), h("div", { class: "dim" }, "Загружаю…"));
    (async () => {
      let s;
      try { s = await get("/api/system"); } catch (e) { fail(e); close(); return; }
      S.system = s;
      const gb = (n) => (n / 2 ** 30).toFixed(1);
      const row = (k, v) => [h("dt", {}, k), h("dd", {}, v)];
      const clearBtn = h("button", { class: "btn btn-sm", disabled: !s.cache_bytes, onClick: async () => {
        try { const r = await post("/api/system/clear-cache", {}); toast(`Освобождено ${fmtBytes(r.freed)}`); close(); } catch (e) { fail(e); }
      } }, "Очистить");
      clear(box,
        h("h2", {}, "Система"),
        h("dl", { class: "kv" },
          ...row("Видеокарта", s.gpu ? `${s.gpu.name.replace("NVIDIA GeForce ", "")}, свободно ${gb(s.gpu.vram_free)} из ${gb(s.gpu.vram_total)} ГБ` : "не найдена"),
          ...row("Диск данных", `свободно ${gb(s.disk_data.free)} из ${gb(s.disk_data.total)} ГБ`),
          ...row("Диск моделей", `свободно ${gb(s.disk_models.free)} из ${gb(s.disk_models.total)} ГБ`),
          ...row("ffmpeg", s.ffmpeg ? "найден" : "не найден")),
        h("div", { class: "card" }, h("h3", {}, "Модели"),
          h("div", { class: "models" }, s.models.map((m) => h("div", { class: "m" }, icon(m.ok ? "check" : "err", 15), h("span", {}, m.name), h("span", {}, m.ok ? fmtBytes(m.size) : "нет")))),
          s.models.some((m) => !m.ok) && h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, "Не все модели скачаны. Запустите scripts\\download_models.py: после этого VOLUMED работает без интернета."))),
        h("div", { class: "card" }, h("h3", {}, "Папки"),
          h("dl", { class: "kv" }, ...row("Данные", s.data_dir), ...row("Модели", s.models_dir), ...row("Экспорт XML", s.export_dir)),
          h("div", { class: "row" }, h("button", { class: "btn btn-sm", onClick: () => post("/api/open-folder", {}).catch(fail) }, icon("folder", 14), "Открыть папку экспорта"))),
        h("div", { class: "card" }, h("h3", {}, "Кеш кадров и копий для плеера"),
          h("div", { class: "row" }, h("span", { class: "muted grow" }, `${fmtBytes(s.cache_bytes)}. Всё это строится заново, когда понадобится.`), clearBtn)),
        h("div", { class: "card" }, h("h3", {}, "Клавиши"),
          h("dl", { class: "kv" }, ...row("Пробел", "играть и пауза"), ...row("I и O", "начало и конец отрезка"), ...row("← и →", "перемотка на секунду, с Shift на 0,1 с"),
            ...row("Ctrl+K", "перейти к строке запроса"), ...row("Ctrl+B", "показать или скрыть библиотеку"))),
        h("div", { class: "foot" }, h("button", { class: "btn", onClick: close }, "Готово")));
    })();
  });
}
