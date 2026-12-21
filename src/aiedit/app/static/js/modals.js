// Окна: добавление видео, 6-вкладочное меню настроек и хот-свапа моделей, подтверждение.

import { get, post, patch } from "./api.js";
import { S, emit, select, toast, fail, refreshMedia } from "./state.js";
import { h, clear, icon, fmtBytes } from "./util.js";
import { getLang, setLang, t } from "./i18n.js";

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

export function confirmBox(title, text, okLabel) {
  return new Promise((resolve) => {
    modal((box, close) => clear(box,
      h("h2", {}, title), text && h("p", { class: "lead" }, text),
      h("div", { class: "foot" },
        h("button", { class: "btn btn-ghost", onClick: () => { close(); resolve(false); } }, t("cancel")),
        h("button", { class: "btn btn-primary", onClick: () => { close(); resolve(true); }, autofocus: true }, okLabel || t("confirm")))));
  });
}

export function openAddModal(initialPaths = []) {
  modal((box, close) => {
    const paths = h("textarea", { class: "input", rows: 4, style: { height: "auto", padding: "10px 12px", resize: "vertical" }, spellcheck: "false",
      placeholder: "F:\\video\\clip.mp4", "aria-label": "Paths" });
    paths.value = initialPaths.join("\n");
    const lang = h("select", { class: "select", "aria-label": t("speech_lang") },
      h("option", { value: "auto" }, t("auto_detect")), h("option", { value: "ru" }, "Русский"), h("option", { value: "en" }, "English"));
    const go = h("button", { class: "btn btn-primary" }, t("add"));
    const refresh = () => { go.disabled = !paths.value.trim(); };
    paths.addEventListener("input", refresh); refresh();

    const pick = h("button", { class: "btn", onClick: async () => {
      try {
        const { paths: picked } = await post("/api/pick-files", {});
        if (picked.length) { paths.value = [paths.value.trim(), ...picked].filter(Boolean).join("\n"); refresh(); }
      } catch (e) { fail(e); }
    } }, icon("folder", 16), t("pick_files"));

    go.addEventListener("click", async () => {
      const list = paths.value.split("\n").map((s) => s.trim()).filter(Boolean);
      go.disabled = true; go.textContent = t("adding");
      let first = null, failed = 0;
      for (const p of list) {
        try {
          const r = await post("/api/media", { path: p, language: lang.value });
          first ||= r.media_id;
          toast(r.existed ? `${r.item.name} ✓` : `${r.item.name} +`);
        } catch (e) { failed++; fail(e); }
      }
      await refreshMedia();
      if (first) { select(first); S.inspOff = false; emit("insp"); }
      if (!failed) close(); else { go.disabled = false; go.textContent = t("add"); }
    });

    clear(box,
      h("h2", {}, t("add_video")),
      h("p", { class: "lead" }, t("add_lead")),
      h("div", { class: "row" }, pick, h("span", { class: "dim", style: { fontSize: "12.5px" } }, t("or_paste_paths"))),
      paths,
      h("div", { class: "field" }, h("label", {}, t("speech_lang")), lang),
      h("div", { class: "foot" }, h("button", { class: "btn btn-ghost", onClick: close }, t("cancel")), go));
    setTimeout(() => paths.focus(), 30);
  });
}

const TABS = [
  ["general", "sliders", "set_general"],
  ["analysis", "wave", "set_analysis"],
  ["models", "spark", "set_models"],
  ["library", "film", "set_library"],
  ["llm", "quote", "set_llm"],
  ["system", "info", "set_system"],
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
        h("h2", {}, t("settings_title")),
        ...TABS.map(([id, ic, key]) =>
          h("button", { class: tab === id ? "on" : "", onClick: () => { tab = id; renderNav(); renderBody(); } }, icon(ic, 15), t(key))),
        h("div", { style: { flex: "1" } }),
        h("button", { onClick: close }, icon("close", 15), t("close")));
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
      const offline = toggle(t("offline_mode"), g.offline_mode, (v) => savePatch({ general: { offline_mode: v } }));
      const uiLang = h("select", { class: "select", onChange: (e) => setLang(e.target.value) },
        h("option", { value: "ru", selected: getLang() === "ru" }, "Русский"),
        h("option", { value: "en", selected: getLang() === "en" }, "English"));
      const lang = h("select", { class: "select" },
        h("option", { value: "auto", selected: g.default_lang === "auto" }, "Auto"),
        h("option", { value: "ru", selected: g.default_lang === "ru" }, "Русский"),
        h("option", { value: "en", selected: g.default_lang === "en" }, "English"));
      const mNvme = h("input", { class: "input", value: g.models_dir_nvme, spellcheck: "false" });
      const mHdd = h("input", { class: "input", value: g.models_dir_hdd, spellcheck: "false" });
      const exp = h("input", { class: "input", value: g.export_dir, spellcheck: "false" });

      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, t("set_general")),
          h("button", { class: "btn btn-sm", onClick: () => post("/api/open-folder", {}).catch(fail) }, icon("folder", 14), t("open_export"))),
        ...(cfgMeta?.warnings || []).map((w) => h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, w))),
        restartNeeded.length ? h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, `Restart required: ${restartNeeded.join(", ")}`)) : null,
        h("div", { class: "field" }, h("label", {}, t("ui_lang_label")), uiLang),
        offline,
        h("div", { class: "field" }, h("label", {}, t("default_lang")), lang),
        h("div", { class: "field" }, h("label", {}, t("models_nvme")), mNvme),
        h("div", { class: "field" }, h("label", {}, t("models_hdd")), mHdd),
        h("div", { class: "field" }, h("label", {}, t("export_dir")), exp),
        h("div", { class: "row" },
          h("button", { class: "btn btn-primary", onClick: () => savePatch({ general: { default_lang: lang.value, models_dir_nvme: mNvme.value, models_dir_hdd: mHdd.value, export_dir: exp.value } }, t("settings_saved")) }, t("save")),
          h("span", { class: "dim", style: { fontSize: "12px" } }, t("forbid_c"))));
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
      const useCuda = toggle(t("onnx_cuda"), a.onnx_providers.includes("CUDAExecutionProvider"), (v) =>
        savePatch({ analysis: { onnx_providers: v ? ["CUDAExecutionProvider", "CPUExecutionProvider"] : ["CPUExecutionProvider"] } }, t("settings_saved")));

      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, t("analysis_title")),
          h("button", { class: "btn btn-sm btn-ghost", onClick: async () => {
            try { const r = await post("/api/settings/reset", { section: "analysis" }); cfg = r.settings; toast(t("settings_saved")); renderBody(); } catch (e) { fail(e); }
          } }, t("reset"))),
        useCuda,
        h("div", { class: "set-grid" },
          h("div", { class: "field" }, h("label", {}, t("shot_thr")), shotThr),
          h("div", { class: "field" }, h("label", {}, t("vad_sil")), vadSil),
          h("div", { class: "field" }, h("label", {}, t("obj_conf")), objConf),
          h("div", { class: "field" }, h("label", {}, t("aud_conf")), audConf),
          h("div", { class: "field" }, h("label", {}, t("weak_cos")), weakCos),
          h("div", { class: "field" }, h("label", {}, t("yolo_sz")), yoloSz),
          h("div", { class: "field" }, h("label", {}, t("asr_batch")), asrBatch),
          h("div", { class: "field" }, h("label", {}, t("emb_batch")), embBatch)),
        h("div", { class: "row" },
          h("button", { class: "btn btn-primary", onClick: () => savePatch({
            analysis: {
              shot_threshold: Number(shotThr.value), vad_min_silence_ms: Number(vadSil.value),
              object_conf: Number(objConf.value), audio_event_conf: Number(audConf.value),
              semantic_weak_cos: Number(weakCos.value), yolo_imgsz: Number(yoloSz.value),
              asr_batch: Number(asrBatch.value), embed_batch_size: Number(embBatch.value),
            },
          }, t("settings_saved")) }, t("apply"))));
    }

    function renderModels() {
      if (!modelsData) { clear(body, h("div", { class: "dim" }, t("loading"))); return; }
      const v = modelsData.vram || {};
      const unloadBtn = h("button", { class: "btn btn-sm", onClick: async () => {
        try {
          await post("/api/models/unload", {});
          modelsData = await get("/api/models");
          toast(t("unload_vram") + " ✓");
          renderBody();
        } catch (e) { fail(e); }
      } }, t("unload_vram"));
      const presetBtn = (id, key) => h("button", { class: "chip" + (modelsData.preset === id ? " on" : ""), onClick: async () => {
        try { await post("/api/models/preset", { preset: id }); modelsData = await get("/api/models"); cfg = (await get("/api/settings")).settings; toast(t(key)); renderBody(); } catch (e) { fail(e); }
      } }, t(key));
      const idleInput = h("input", { class: "input input-sm", type: "number", value: cfg.models.idle_unload_sec, style: { width: "90px" } });

      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, t("models_title")), unloadBtn),
        h("div", { class: "card" },
          kv([
            [t("active_model"), v.loaded ? `${v.active_model_id} (${v.active_slot})` : t("not_loaded")],
            [t("gpu_status"), v.busy_by || "idle"],
            [t("vram_free"), v.vram_total_mb ? `${(v.vram_free_mb / 1024).toFixed(1)} / ${(v.vram_total_mb / 1024).toFixed(1)} GB` : "CPU"],
            ["D: (NVMe) / F: (LLM)", `${gb(modelsData.disk.nvme_free)} GB / ${gb(modelsData.disk.hdd_free)} GB`],
          ]),
          h("div", { class: "row", style: { flexWrap: "wrap" } },
            h("span", { class: "dim", style: { fontSize: "12px" } }, t("profile")),
            presetBtn("eco", "preset_eco"), presetBtn("balanced", "preset_balanced"), presetBtn("quality", "preset_quality"),
            h("span", { class: "grow" }),
            h("span", { class: "dim", style: { fontSize: "12px" } }, t("auto_unload")),
            idleInput,
            h("button", { class: "btn btn-sm", onClick: () => savePatch({ models: { idle_unload_sec: Number(idleInput.value) } }, t("settings_saved")) }, t("ok")))),
        ...modelsData.slots.map((sl) => {
          const isEn = getLang() === "en";
          const slotTitle = isEn ? (sl.title_en || sl.title) : sl.title;
          const sel = h("select", { class: "select", onChange: async (e) => {
            try {
              await post("/api/models/select", { slot: sl.slot, model_id: e.target.value, on_change: "mark_stale" });
              modelsData = await get("/api/models");
              toast(`${slotTitle}: ${e.target.value}`);
              await refreshMedia();
              renderBody();
            } catch (err) { fail(err); }
          } }, sl.options.map((o) => h("option", { value: o.id, selected: o.active }, `${isEn ? (o.label_en || o.label) : o.label}${o.installed ? "" : ` (${t("not_installed")})`}`)));
          const cur = sl.options.find((o) => o.active) || sl.options[0];
          const curNotes = cur ? (isEn ? (cur.notes_en || cur.notes) : cur.notes) : "";
          return h("div", { class: "slot-card" },
            h("div", { class: "slot-top" }, h("b", {}, slotTitle),
              h("span", { class: "chip" + (cur?.installed ? " on" : " warn") }, cur?.installed ? t("installed") : t("not_installed"))),
            sel,
            cur && h("div", { class: "slot-meta" },
              h("span", {}, `VRAM ≈ ${cur.vram_gb} GB`),
              h("span", {}, cur.size_bytes ? fmtBytes(cur.size_bytes) : `≈ ${cur.disk_gb} GB`),
              curNotes && h("span", {}, curNotes)));
        }));
    }

    function renderLibrary() {
      const l = cfg.library;
      const sortSel = h("select", { class: "select", onChange: (e) => savePatch({ library: { default_sort: e.target.value } }, t("settings_saved")) },
        h("option", { value: "updated_desc", selected: l.default_sort === "updated_desc" }, t("sort_updated_desc")),
        h("option", { value: "created_desc", selected: l.default_sort === "created_desc" }, t("sort_created_desc")),
        h("option", { value: "name_asc", selected: l.default_sort === "name_asc" }, t("sort_name_asc")),
        h("option", { value: "duration_desc", selected: l.default_sort === "duration_desc" }, t("sort_duration_desc")),
        h("option", { value: "size_desc", selected: l.default_sort === "size_desc" }, t("sort_size_desc")));
      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, t("lib_title"))),
        h("div", { class: "field" }, h("label", {}, t("default_sort")), sortSel),
        toggle(t("calc_disk"), l.auto_calc_disk_usage, (v) => savePatch({ library: { auto_calc_disk_usage: v } }, t("settings_saved"))),
        toggle(t("keep_old_emb"), l.keep_old_embeddings_on_swap, (v) => savePatch({ library: { keep_old_embeddings_on_swap: v } }, t("settings_saved"))),
        h("div", { class: "card" }, h("h3", {}, t("cache_title")),
          h("div", { class: "row" },
            h("span", { class: "muted grow" }, `${sysData ? fmtBytes(sysData.cache_bytes) : "—"}. ${t("cache_desc")}`),
            h("button", { class: "btn btn-sm", onClick: async () => {
              try { const r = await post("/api/system/clear-cache", {}); sysData = await get("/api/system"); toast(fmtBytes(r.freed)); renderBody(); } catch (e) { fail(e); }
            } }, t("clear")))));
    }

    function renderLLM() {
      const m = cfg.llm;
      const mode = h("select", { class: "select" },
        h("option", { value: "managed_llama_server", selected: m.mode === "managed_llama_server" }, t("llm_mode_managed")),
        h("option", { value: "openai_http", selected: m.mode === "openai_http" }, t("llm_mode_http")));
      const baseUrl = h("input", { class: "input", value: m.base_url, spellcheck: "false" });
      const modelId = h("input", { class: "input", value: m.model_id, spellcheck: "false" });
      const gguf = h("input", { class: "input", value: m.gguf_path, placeholder: "F:\\ai-edit\\models_llm\\<model>.gguf", spellcheck: "false" });
      const srv = h("input", { class: "input", value: m.llama_server_path, placeholder: "D:\\ai-edit\\tools\\llama\\llama-server.exe", spellcheck: "false" });
      const ngl = h("input", { class: "input", type: "number", value: m.gpu_layers });
      const ctx = h("input", { class: "input", type: "number", value: m.ctx_size });
      const temp = h("input", { class: "input", type: "number", step: "0.05", value: m.temperature });
      const st = llmData || {};

      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, t("set_llm")),
          h("button", { class: "btn btn-sm", onClick: async () => {
            try {
              const r = await post("/api/llm/test", {});
              llmData = r.status;
              toast(r.ok ? "JSON OK!" : (r.status?.last_error || t("llm_off")), r.ok ? "info" : "err");
              renderBody();
            } catch (e) { fail(e); }
          } }, t("test_json"))),
        toggle(t("llm_enable"), m.enabled, (v) => savePatch({ llm: { enabled: v } }, t("settings_saved"))),
        h("div", { class: "card" }, kv([
          [t("llm_status"), st.reachable ? t("llm_reachable") : st.running ? t("llm_running") : t("llm_off")],
          ["llama-server.exe", st.llama_server_found ? t("llm_found") : t("llm_not_found")],
          [t("gguf_on_disk"), st.gguf_installed ? t("llm_found") : t("not_installed")],
          st.avg_latency_ms != null && [t("avg_latency"), `${st.avg_latency_ms} ms`],
        ]), st.last_error && h("div", { class: "msg warn" }, icon("warn", 15), h("span", {}, st.last_error))),
        h("div", { class: "field" }, h("label", {}, t("llm_mode")), mode),
        h("div", { class: "set-grid" },
          h("div", { class: "field" }, h("label", {}, "Base URL"), baseUrl),
          h("div", { class: "field" }, h("label", {}, "Model ID"), modelId),
          h("div", { class: "field" }, h("label", {}, t("gpu_layers")), ngl),
          h("div", { class: "field" }, h("label", {}, t("ctx_size")), ctx),
          h("div", { class: "field" }, h("label", {}, t("temperature")), temp)),
        h("div", { class: "field" }, h("label", {}, t("gguf_path")), gguf),
        h("div", { class: "field" }, h("label", {}, t("srv_path")), srv),
        h("div", { class: "row" },
          h("button", { class: "btn btn-primary", onClick: () => savePatch({
            llm: {
              mode: mode.value, base_url: baseUrl.value, model_id: modelId.value,
              gpu_layers: Number(ngl.value), ctx_size: Number(ctx.value),
              temperature: Number(temp.value), gguf_path: gguf.value, llama_server_path: srv.value,
            },
          }, t("settings_saved")) }, t("save"))),
        h("div", { class: "stack" },
          toggle(t("feat_expand"), m.features.query_expand, (v) => savePatch({ llm: { features: { query_expand: v } } }, t("settings_saved"))),
          toggle(t("feat_router"), m.features.search_router, (v) => savePatch({ llm: { features: { search_router: v } } }, t("settings_saved"))),
          toggle(t("feat_summary"), m.features.shot_summaries, (v) => savePatch({ llm: { features: { shot_summaries: v } } }, t("settings_saved"))),
          toggle(t("feat_cleanup"), m.features.transcript_cleanup, (v) => savePatch({ llm: { features: { transcript_cleanup: v } } }, t("settings_saved")))));
    }

    function renderSystem() {
      const s = sysData;
      if (!s) { clear(body, h("div", { class: "dim" }, t("loading"))); return; }
      clear(body,
        h("div", { class: "set-head" }, h("h3", {}, t("set_system"))),
        h("div", { class: "card" }, kv([
          [t("gpu"), s.gpu ? `${s.gpu.name.replace("NVIDIA GeForce ", "")}, ${gb(s.gpu.vram_free)} / ${gb(s.gpu.vram_total)} GB` : t("gpu_not_found")],
          [t("disk_data"), `${gb(s.disk_data.free)} / ${gb(s.disk_data.total)} GB`],
          [t("disk_models"), `${gb(s.disk_models.free)} / ${gb(s.disk_models.total)} GB`],
          ["ffmpeg", s.ffmpeg ? "OK" : t("no")],
          [t("settings_file"), cfgMeta?.path || "data/settings.json"],
        ])),
        h("div", { class: "card" }, h("h3", {}, t("hotkeys")),
          kv([
            ["Space", t("hk_space")],
            ["I / O", t("hk_io")],
            ["← / →", t("hk_arrows")],
            ["Ctrl+K", t("hk_k")],
            ["Ctrl+B", t("hk_b")],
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
