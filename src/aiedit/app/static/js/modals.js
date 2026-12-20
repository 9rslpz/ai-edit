// Окна: добавление видео, 6-вкладочное меню настроек и хот-свапа моделей, подтверждение.

import { get, post, patch } from "./api.js";
import { S, emit, select, toast, fail, refreshMedia } from "./state.js";
import { h, clear, icon, fmtBytes } from "./util.js";

function modal(build, extraClass = "") {
  const back = h("div", { class: "modal-back", onMousedown: (e) => { if (e.target === back) close(); } });
  const close = () => { back.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", onKey);
  const box = h("div", { class: ("modal " + extraClass).trim(), role: "dialog", "aria-modal": "true" });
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

const TABS = [
  ["general", "sliders", "Общее и пути"],
  ["analysis", "wave", "Анализ"],
  ["models", "spark", "Модели и VRAM"],
  ["library", "film", "Библиотека"],
  ["llm", "quote", "Локальные LLM"],
  ["system", "info", "Система"],
];

export async function openSettings(initialTab = "general") {
  modal((box, close) => {
    let tab = TABS.some((t) => t[0] === initialTab) ? initialTab : "general";
    let cfg = null, cfgMeta = null, modelsData = null, sysData = null, llmData = null;
    let restartNeeded = [];

    const nav = h("div", { class: "set-nav" });
    const body = h("div", { class: "set-body" }, h("div", { class: "dim" }, "Загружаю настройки…"));
    clear(box, nav, body);

    const gb = (n) => (n / 2 ** 30).toFixed(1);
    const kv = (rows) => h("dl", { class: "kv" }, rows.filter(Boolean).flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));

    function renderNav() {
      clear(nav,
        h("h2", {}, "Настройки"),
        ...TABS.map(([id, ic, label]) =>
          h("button", { class: tab === id ? "on" : "", onClick: () => { tab = id; renderNav(); renderBody(); } }, icon(ic, 15), label)),
        h("div", { style: { flex: "1" } }),
        h("button", { onClick: close }, icon("close", 15), "Закрыть"));
    }

    async function savePatch(p, msg = "Настройки сохранены") {
      try {
        const res = await patch("/api/settings", p);
        cfg = res.settings;
        cfgMeta = { ...cfgMeta, env_overrides: res.env_overrides, warnings: res.warnings };
        if (res.requires_restart?.length) restartNeeded = [...new Set([...restartNeeded, ...res.requires_restart])];
        const extra = res.reloaded_slots?.length ? ` (выгружены слоты: ${res.reloaded_slots.join(", ")})` : "";
        toast(msg + extra);
        if (tab === "models") modelsData = await get("/api/models");
        if (tab === "llm") llmData = await get("/api/llm/status");
        renderBody();
      } catch (e) { fail(e); }
    }

    function toggle(label, checked, onChange) {
      return h("label", { class: "toggle" },
        h("span", {}, label),
        h("input", { type: "checkbox", checked, onChange: (e) => onChange(e.target.checked) }));
    }

    function renderGeneral() {
      const g = cfg.general;
      const offline = toggle("Офлайн-режим (запретить походы в сеть)", g.offline_mode, (v) => savePatch({ general: { offline_mode: v } }));
      const lang = h("select", { class: "select" },
        h("option", { value: "auto", selected: g.default_lang === "auto" }, "Автоматически"),
        h("option", { value: "ru", selected: g.default_lang === "ru" }, "Русский"),
        h("option", { value: "en", selected: g.default_lang === "en" }, "English"));
      const mNvme = h("input", { class: "input", value: g.models_dir_nvme, spellcheck: "false" });
      const mHdd = h("input", { class: "input", value: g.models_dir_hdd, spellcheck: "false" });
      const exp = h("input", { class: "input", value: g.export_dir, spellcheck: "false" });

      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, "Общее и пути"),
          h("button", { class: "btn btn-sm", onClick: () => post("/api/open-folder", {}).catch(fail) }, icon("folder", 14), "Открыть экспорт")),
        ...(cfgMeta?.warnings || []).map((w) => h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, w))),
        restartNeeded.length ? h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, `Нужен перезапуск VOLUMED для применения: ${restartNeeded.join(", ")}`)) : null,
        offline,
        h("div", { class: "field" }, h("label", {}, "Язык речи по умолчанию"), lang),
        h("div", { class: "field" }, h("label", {}, "Папка моделей NVMe (D:)"), mNvme),
        h("div", { class: "field" }, h("label", {}, "Папка весов LLM GGUF (F:, бережём SSD)"), mHdd),
        h("div", { class: "field" }, h("label", {}, "Папка экспорта FCP7 XML"), exp),
        h("div", { class: "row" },
          h("button", { class: "btn btn-primary", onClick: () => savePatch({ general: { default_lang: lang.value, models_dir_nvme: mNvme.value, models_dir_hdd: mHdd.value, export_dir: exp.value } }) }, "Сохранить"),
          h("span", { class: "dim", style: { fontSize: "12px" } }, "Запись путей на диск C: запрещена.")));
    }

    function renderAnalysis() {
      const a = cfg.analysis;
      const num = (v, step = "0.05") => h("input", { class: "input", type: "number", step, value: v });
      const shotThr = num(a.shot_threshold, "0.05");
      const vadSil = num(a.vad_min_silence_ms, "50");
      const objConf = num(a.object_conf, "0.05");
      const audConf = num(a.audio_event_conf, "0.05");
      const weakCos = num(a.semantic_weak_cos, "0.005");
      const asrBatch = num(a.asr_batch, "1");
      const embBatch = num(a.embed_batch_size, "1");
      const yoloSz = num(a.yolo_imgsz, "32");
      const useCuda = toggle("ONNX CUDA (GPU, иначе только CPU)", a.onnx_providers.includes("CUDAExecutionProvider"), (v) =>
        savePatch({ analysis: { onnx_providers: v ? ["CUDAExecutionProvider", "CPUExecutionProvider"] : ["CPUExecutionProvider"] } }));

      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, "Анализ и пороги"),
          h("button", { class: "btn btn-sm btn-ghost", onClick: async () => {
            try { const r = await post("/api/settings/reset", { section: "analysis" }); cfg = r.settings; toast("Сброшено к дефолтам"); renderBody(); } catch (e) { fail(e); }
          } }, "Сбросить")),
        useCuda,
        h("div", { class: "set-grid" },
          h("div", { class: "field" }, h("label", {}, "Порог склеек (TransNetV2)"), shotThr),
          h("div", { class: "field" }, h("label", {}, "Мин. пауза VAD (мс)"), vadSil),
          h("div", { class: "field" }, h("label", {}, "Порог уверенности YOLO"), objConf),
          h("div", { class: "field" }, h("label", {}, "Порог событий звука CED"), audConf),
          h("div", { class: "field" }, h("label", {}, "Порог слабого сходства SigLIP"), weakCos),
          h("div", { class: "field" }, h("label", {}, "Размер кадра YOLO (px)"), yoloSz),
          h("div", { class: "field" }, h("label", {}, "Батч ASR"), asrBatch),
          h("div", { class: "field" }, h("label", {}, "Батч SigLIP"), embBatch)),
        h("div", { class: "row" },
          h("button", { class: "btn btn-primary", onClick: () => savePatch({
            analysis: {
              shot_threshold: Number(shotThr.value), vad_min_silence_ms: Number(vadSil.value),
              object_conf: Number(objConf.value), audio_event_conf: Number(audConf.value),
              semantic_weak_cos: Number(weakCos.value), yolo_imgsz: Number(yoloSz.value),
              asr_batch: Number(asrBatch.value), embed_batch_size: Number(embBatch.value),
            },
          }) }, "Применить")));
    }

    function renderModels() {
      if (!modelsData) { clear(body, h("div", { class: "dim" }, "Загружаю реестр моделей…")); return; }
      const v = modelsData.vram || {};
      const unloadBtn = h("button", { class: "btn btn-sm", onClick: async () => {
        try {
          const r = await post("/api/models/unload", {});
          modelsData = await get("/api/models");
          toast(r.released ? "Модель выгружена из VRAM" : "В VRAM ничего не загружено");
          renderBody();
        } catch (e) { fail(e); }
      } }, "Освободить VRAM");
      const presetBtn = (id, title) => h("button", { class: "chip" + (modelsData.preset === id ? " on" : ""), onClick: async () => {
        try { await post("/api/models/preset", { preset: id }); modelsData = await get("/api/models"); cfg = (await get("/api/settings")).settings; toast(`Применён профиль «${title}»`); renderBody(); } catch (e) { fail(e); }
      } }, title);
      const idleInput = h("input", { class: "input input-sm", type: "number", value: cfg.models.idle_unload_sec, style: { width: "90px" } });

      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, "Модели и хот-свап"), unloadBtn),
        h("div", { class: "card" },
          kv([
            ["Активная модель", v.loaded ? `${v.active_model_id} (${v.active_slot})` : "не загружена"],
            ["Статус GPU", v.busy_by || "idle"],
            ["VRAM свободно", v.vram_total_mb ? `${(v.vram_free_mb / 1024).toFixed(1)} из ${(v.vram_total_mb / 1024).toFixed(1)} ГБ` : "CPU"],
            ["Диск D: (NVMe) / F: (LLM)", `${gb(modelsData.disk.nvme_free)} ГБ / ${gb(modelsData.disk.hdd_free)} ГБ`],
          ]),
          h("div", { class: "row", style: { flexWrap: "wrap" } },
            h("span", { class: "dim", style: { fontSize: "12px" } }, "Профиль:"),
            presetBtn("eco", "Эко"), presetBtn("balanced", "Баланс"), presetBtn("quality", "Качество"),
            h("span", { class: "grow" }),
            h("span", { class: "dim", style: { fontSize: "12px" } }, "Автовыгрузка (с):"),
            idleInput,
            h("button", { class: "btn btn-sm", onClick: () => savePatch({ models: { idle_unload_sec: Number(idleInput.value) } }) }, "Ок"))),
        ...modelsData.slots.map((sl) => {
          const sel = h("select", { class: "select", onChange: async (e) => {
            try {
              await post("/api/models/select", { slot: sl.slot, model_id: e.target.value, on_change: "mark_stale" });
              modelsData = await get("/api/models");
              toast(`Слот «${sl.title}» переключён на ${e.target.value}`);
              await refreshMedia();
              renderBody();
            } catch (err) { fail(err); }
          } }, sl.options.map((o) => h("option", { value: o.id, selected: o.active }, `${o.label}${o.installed ? "" : " (нет на диске)"}`)));
          const cur = sl.options.find((o) => o.active) || sl.options[0];
          return h("div", { class: "slot-card" },
            h("div", { class: "slot-top" }, h("b", {}, sl.title),
              h("span", { class: "chip" + (cur?.installed ? " on" : " warn") }, cur?.installed ? "установлено" : "не скачано")),
            sel,
            cur && h("div", { class: "slot-meta" },
              h("span", {}, `VRAM ≈ ${cur.vram_gb} ГБ`),
              h("span", {}, cur.size_bytes ? `на диске ${fmtBytes(cur.size_bytes)}` : `оценка ${cur.disk_gb} ГБ`),
              h("span", {}, cur.notes)));
        }));
    }

    function renderLibrary() {
      const l = cfg.library;
      const sortSel = h("select", { class: "select", onChange: (e) => savePatch({ library: { default_sort: e.target.value } }) },
        h("option", { value: "updated_desc", selected: l.default_sort === "updated_desc" }, "Сначала обновлённые"),
        h("option", { value: "created_desc", selected: l.default_sort === "created_desc" }, "Сначала добавленные"),
        h("option", { value: "name_asc", selected: l.default_sort === "name_asc" }, "По имени (А–Я)"),
        h("option", { value: "duration_desc", selected: l.default_sort === "duration_desc" }, "По длительности"),
        h("option", { value: "size_desc", selected: l.default_sort === "size_desc" }, "По размеру индекса"));
      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, "Библиотека и кеш")),
        h("div", { class: "field" }, h("label", {}, "Сортировка по умолчанию"), sortSel),
        toggle("Считать размер производных файлов на диске", l.auto_calc_disk_usage, (v) => savePatch({ library: { auto_calc_disk_usage: v } })),
        toggle("Сохранять старые эмбеддинги при смене Embed-модели", l.keep_old_embeddings_on_swap, (v) => savePatch({ library: { keep_old_embeddings_on_swap: v } })),
        h("div", { class: "card" }, h("h3", {}, "Кеш кадров и копий для плеера"),
          h("div", { class: "row" },
            h("span", { class: "muted grow" }, `${sysData ? fmtBytes(sysData.cache_bytes) : "—"}. Всё это строится заново при необходимости.`),
            h("button", { class: "btn btn-sm", onClick: async () => {
              try { const r = await post("/api/system/clear-cache", {}); sysData = await get("/api/system"); toast(`Освобождено ${fmtBytes(r.freed)}`); renderBody(); } catch (e) { fail(e); }
            } }, "Очистить"))));
    }

    function renderLLM() {
      const m = cfg.llm;
      const mode = h("select", { class: "select" },
        h("option", { value: "managed_llama_server", selected: m.mode === "managed_llama_server" }, "Управляемый llama-server.exe (tools/llama/)"),
        h("option", { value: "openai_http", selected: m.mode === "openai_http" }, "Внешний OpenAI API (Ollama / LM Studio)"));
      const baseUrl = h("input", { class: "input", value: m.base_url, spellcheck: "false" });
      const modelId = h("input", { class: "input", value: m.model_id, spellcheck: "false" });
      const gguf = h("input", { class: "input", value: m.gguf_path, placeholder: "По умолчанию F:\\ai-edit\\models_llm\\<модель>.gguf", spellcheck: "false" });
      const srv = h("input", { class: "input", value: m.llama_server_path, placeholder: "По умолчанию D:\\ai-edit\\tools\\llama\\llama-server.exe", spellcheck: "false" });
      const ngl = h("input", { class: "input", type: "number", value: m.gpu_layers });
      const ctx = h("input", { class: "input", type: "number", value: m.ctx_size });
      const temp = h("input", { class: "input", type: "number", step: "0.05", value: m.temperature });
      const st = llmData || {};

      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, "Локальные LLM"),
          h("button", { class: "btn btn-sm", onClick: async () => {
            try {
              const r = await post("/api/llm/test", {});
              llmData = r.status;
              toast(r.ok ? "LLM ответила валидным JSON!" : (r.status?.last_error || "LLM недоступна"), r.ok ? "info" : "err");
              renderBody();
            } catch (e) { fail(e); }
          } }, "Проверить JSON")),
        toggle("Включить локальную LLM (помощь с запросами и метаданными)", m.enabled, (v) => savePatch({ llm: { enabled: v } })),
        h("div", { class: "card" }, kv([
          ["Статус", st.reachable ? "доступна" : st.running ? "запущена" : "выключена / не подключена"],
          ["llama-server.exe", st.llama_server_found ? "найден" : "не найден (нужен для managed режима)"],
          ["GGUF на диске", st.gguf_installed ? "найден" : "не найден"],
          st.avg_latency_ms != null && ["Средняя задержка", `${st.avg_latency_ms} мс`],
        ]), st.last_error && h("div", { class: "msg warn" }, icon("warn", 15), h("span", {}, st.last_error))),
        h("div", { class: "field" }, h("label", {}, "Режим подключения"), mode),
        h("div", { class: "set-grid" },
          h("div", { class: "field" }, h("label", {}, "Base URL"), baseUrl),
          h("div", { class: "field" }, h("label", {}, "Model ID"), modelId),
          h("div", { class: "field" }, h("label", {}, "GPU Layers (-1 = все, 0 = CPU)"), ngl),
          h("div", { class: "field" }, h("label", {}, "Контекст (tokens)"), ctx),
          h("div", { class: "field" }, h("label", {}, "Температура"), temp)),
        h("div", { class: "field" }, h("label", {}, "Путь к GGUF (необязательно)"), gguf),
        h("div", { class: "field" }, h("label", {}, "Путь к llama-server.exe (необязательно)"), srv),
        h("div", { class: "row" },
          h("button", { class: "btn btn-primary", onClick: () => savePatch({
            llm: {
              mode: mode.value, base_url: baseUrl.value, model_id: modelId.value,
              gpu_layers: Number(ngl.value), ctx_size: Number(ctx.value),
              temperature: Number(temp.value), gguf_path: gguf.value, llama_server_path: srv.value,
            },
          }) }, "Сохранить")),
        h("div", { class: "stack" },
          toggle("RU↔EN расширение запросов для SigLIP 2", m.features.query_expand, (v) => savePatch({ llm: { features: { query_expand: v } } })),
          toggle("Умная маршрутизация поиска (LLMRouter)", m.features.search_router, (v) => savePatch({ llm: { features: { search_router: v } } })),
          toggle("Саммари и заголовки для шотов", m.features.shot_summaries, (v) => savePatch({ llm: { features: { shot_summaries: v } } })),
          toggle("Очистка/пунктуация транскрипта", m.features.transcript_cleanup, (v) => savePatch({ llm: { features: { transcript_cleanup: v } } }))));
    }

    function renderSystem() {
      const s = sysData;
      if (!s) { clear(body, h("div", { class: "dim" }, "Загружаю сведения…")); return; }
      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, "Система")),
        h("div", { class: "card" }, kv([
          ["Видеокарта", s.gpu ? `${s.gpu.name.replace("NVIDIA GeForce ", "")}, свободно ${gb(s.gpu.vram_free)} из ${gb(s.gpu.vram_total)} ГБ` : "не найдена"],
          ["Диск данных (F:)", `свободно ${gb(s.disk_data.free)} из ${gb(s.disk_data.total)} ГБ`],
          ["Диск моделей (D:)", `свободно ${gb(s.disk_models.free)} из ${gb(s.disk_models.total)} ГБ`],
          ["ffmpeg", s.ffmpeg ? "найден" : "не найден"],
          ["Файл настроек", cfgMeta?.path || "data/settings.json"],
        ])),
        h("div", { class: "card" }, h("h3", {}, "Клавиши"),
          kv([
            ["Пробел", "играть и пауза"],
            ["I и O", "начало и конец отрезка"],
            ["← и →", "перемотка на 1 с, с Shift на 0,1 с"],
            ["Ctrl+K", "перейти к строке запроса"],
            ["Ctrl+B", "показать или скрыть библиотеку"],
          ])));
    }

    function renderBody() {
      if (!cfg) return;
      if (tab === "general") renderGeneral();
      else if (tab === "analysis") renderAnalysis();
      else if (tab === "models") renderModels();
      else if (tab === "library") renderLibrary();
      else if (tab === "llm") renderLLM();
      else renderSystem();
    }

    renderNav();
    (async () => {
      try {
        const [setRes, modRes, sysRes, llmRes] = await Promise.all([
          get("/api/settings"), get("/api/models"), get("/api/system"), get("/api/llm/status"),
        ]);
        cfg = setRes.settings;
        cfgMeta = setRes;
        modelsData = modRes;
        sysData = sysRes;
        S.system = sysRes;
        llmData = llmRes;
        renderBody();
      } catch (e) { fail(e); close(); }
    })();
  }, "modal-wide");
}
