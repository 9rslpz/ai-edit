// Монтаж: добавление клипов (с привязкой к паузам и битам), вкладка со списком, маркеры, проверка, экспорт XML.

import { post, put } from "./api.js";
import { S, on, emit, toast, fail, newPlan, select } from "./state.js";
import { h, clear, icon, fmtT, fmtDur, plural, debounce, clamp } from "./util.js";
import { t, getLang } from "./i18n.js";

const FPS = [[23.976023976, "23,976", "23.976"], [24, "24", "24"], [25, "25", "25"], [29.97002997, "29,97", "29.97"], [30, "30", "30"], [50, "50", "50"], [59.94005994, "59,94", "59.94"], [60, "60", "60"]];
const SIZES = [[1920, 1080, "1920×1080 горизонтальное", "1920×1080 landscape"], [1080, 1920, "1080×1920 вертикальное", "1080×1920 vertical"], [1080, 1080, "1080×1080 квадрат", "1080×1080 square"], [1280, 720, "1280×720", "1280×720"], [3840, 2160, "3840×2160 (4K)", "3840×2160 (4K)"]];
const COLORS = { yellow: "#d9c562", red: "#e27882", green: "#7fd1a0", blue: "#4d7cff", purple: "#a78bfa", cyan: "#67d4e0", orange: "#e0a062", white: "#e7ecf4" };

// ---- сохранение и проверка ----
const save = debounce(async () => {
  if (!S.plan) return;
  try {
    const p = await put(`/api/plans/${S.plan.id}`, S.plan.plan);
    S.plan.name = p.name; S.plan.updated_at = p.updated_at;
    const i = S.plans.findIndex((x) => x.id === p.id);
    if (i >= 0) S.plans[i] = { id: p.id, name: p.name, updated_at: p.updated_at, clips: p.clips, duration: p.duration };
    emit("plans");
  } catch (e) { fail(e); }
}, 500);

export async function validatePlan() {
  if (!S.plan) return null;
  try {
    S.plan.report = await post("/api/plans/validate", S.plan.plan);
  } catch (e) { fail(e); }
  emit("report");
  return S.plan.report;
}
const validateSoon = debounce(validatePlan, 600);
export function changed() { save(); validateSoon(); emit("plan-local"); }

let creating = null;       // два быстрых «В монтаж» подряд не должны создать два монтажа
export async function ensurePlan() {
  if (S.plan) return S.plan;
  creating ||= newPlan("").finally(() => { creating = null; });
  await creating;
  return S.plan;
}

/** Добавляет отрезок видео в текущий монтаж. Пауза и бит двигают точки реза, но не больше чем на 1,5 с и не в ноль. */
export async function addClip({ media_id, start, end, note = "" }) {
  await ensurePlan();
  let a = start, b = end;
  const notes = [];
  if (S.snap.speech) {
    try {
      const [sa, sb] = await Promise.all([post("/api/snap/speech", { media_id, time: a }), post("/api/snap/speech", { media_id, time: b })]);
      if (!sa.no_speech) {
        const na = Math.abs(sa.delta_ms) <= 1500 ? sa.snapped : a, nb = Math.abs(sb.delta_ms) <= 1500 ? sb.snapped : b;
        if (nb - na >= 0.25) {
          if (na !== a) notes.push(`начало ${na > a ? "+" : "−"}${Math.abs(na - a).toFixed(2)} с к паузе`);
          if (nb !== b) notes.push(`конец ${nb > b ? "+" : "−"}${Math.abs(nb - b).toFixed(2)} с к паузе`);
          a = na; b = nb;
        }
      } else if (S.snap.beat) {
        ({ a, b } = await snapBeats(media_id, a, b, notes));
      }
    } catch (e) { fail(e); }
  } else if (S.snap.beat) {
    try { ({ a, b } = await snapBeats(media_id, a, b, notes)); } catch (e) { fail(e); }
  }
  const dur = S.byId[media_id]?.duration ?? Infinity;
  a = clamp(a, 0, dur); b = clamp(b, 0, dur);
  S.plan.plan.clips.push({ media_id, src_in: round(a), src_out: round(b), track: "V1", audio: true, note });
  changed();
  toast(`В монтаж: ${fmtT(a)}–${fmtT(b)}${notes.length ? ` (${notes.join(", ")})` : ""}`, "info", 5000, { label: "Открыть", fn: () => { S.insp = "plan"; S.inspOff = false; emit("insp"); } });
}

async function snapBeats(media_id, a, b, notes) {
  const [sa, sb] = await Promise.all([post("/api/snap/beat", { media_id, time: a, tolerance_ms: 120 }), post("/api/snap/beat", { media_id, time: b, tolerance_ms: 120 })]);
  const ms = (v) => `${v > 0 ? "+" : ""}${Math.round(v)} мс`;
  const na = sa.downbeat ?? sa.beat, nb = sb.beat ?? sb.downbeat;       // начало лучше на сильную долю, конец на любой бит
  if (na != null && na !== a) notes.push(`начало на бит ${ms(sa.downbeat != null ? sa.downbeat_delta_ms : sa.beat_delta_ms)}`);
  if (nb != null && nb !== b) notes.push(`конец на бит ${ms(sb.beat != null ? sb.beat_delta_ms : sb.downbeat_delta_ms)}`);
  return { a: na ?? a, b: nb ?? b };
}
const round = (x) => Math.round(x * 1000) / 1000;

function layout(plan) {
  const ends = {}, out = [];
  for (const c of plan.clips) {
    const len = Math.max(0, c.src_out - c.src_in), start = c.record_start ?? ends[c.track || "V1"] ?? 0;
    out.push({ c, start, end: start + len });
    ends[c.track || "V1"] = Math.max(ends[c.track || "V1"] ?? 0, start + len);
  }
  return out;
}

// ---- вкладка «Монтаж» ----
export function mountPlanTab(root) {
  function field(label, node) { return h("div", { class: "field" }, h("label", {}, label), node); }

  function render() {
    const P = S.plan;
    if (!P) {
      clear(root, h("div", { class: "card" }, h("h3", {}, icon("scissors", 16), t("pn_empty_title")),
        h("p", { class: "muted", style: { margin: 0 } }, t("pn_empty_desc")),
        h("div", { class: "row" }, h("button", { class: "btn btn-primary", onClick: () => newPlan("").catch(fail) }, icon("plus", 16), t("pn_create")))));
      return;
    }
    const plan = P.plan, rep = P.report, lay = layout(plan), total = Math.max(0, ...lay.map((x) => x.end));
    const sev = {};
    for (const [list, k] of [[rep?.warnings, "w"], [rep?.errors, "e"]]) for (const m of list || []) { const g = /клип (\d+)/.exec(m); if (g) sev[+g[1] - 1] = k === "e" || sev[+g[1] - 1] === "e" ? "e" : "w"; }

    const nameIn = h("input", { class: "input", value: plan.name, "aria-label": "Название монтажа", onInput: (e) => { plan.name = e.target.value; P.name = e.target.value; changed(); } });
    const isEn = getLang() === "en";
    const fps = h("select", { class: "select", "aria-label": isEn ? "Frame rate" : "Частота кадров", onChange: (e) => { plan.fps = +e.target.value; changed(); } },
      FPS.map(([v, lRu, lEn]) => h("option", { value: v, selected: Math.abs(v - plan.fps) < 0.01 }, isEn ? `${lEn} fps` : `${lRu} к/с`)));
    const size = h("select", { class: "select", "aria-label": isEn ? "Frame size" : "Размер кадра", onChange: (e) => { const [w, hh] = e.target.value.split("x"); plan.width = +w; plan.height = +hh; changed(); } },
      SIZES.map(([w, hh, lRu, lEn]) => h("option", { value: `${w}x${hh}`, selected: w === plan.width && hh === plan.height }, isEn ? lEn : lRu)));

    const clips = lay.length ? lay.map(({ c, start, end }, i) => {
      const m = S.byId[c.media_id];
      const num = (k) => h("input", { class: "input input-sm", type: "number", step: "0.01", min: "0", value: c[k], style: { width: "78px" }, "aria-label": k === "src_in" ? "Начало, с" : "Конец, с",
        onChange: (e) => { c[k] = Math.max(0, +e.target.value || 0); changed(); } });
      return h("div", { class: "clip" + (sev[i] === "e" ? " errc" : sev[i] === "w" ? " warnc" : "") },
        h("button", { class: "thumb", title: "Показать в плеере", style: m?.thumb ? { backgroundImage: `url(/api/media/${c.media_id}/frame?t=${(c.src_in + c.src_out) / 2}&w=160)` } : {}, onClick: () => { select(c.media_id); S.insp = "player"; emit("insp"); import("./player.js").then((p) => p.seekTo(c.media_id, c.src_in)); } }),
        h("div", { style: { minWidth: 0 } }, h("div", { class: "nm trunc" }, `${i + 1}. ${m?.name || c.media_id}`),
          h("div", { class: "rg" }, h("span", { class: "tc" }, `${fmtT(start)} → ${fmtT(end)}`), h("span", { class: "dim" }, fmtDur(c.src_out - c.src_in)))),
        h("div", { class: "row", style: { gap: "2px" } },
          h("button", { class: "btn btn-icon btn-sm btn-ghost", title: "Выше", "aria-label": "Выше", disabled: i === 0, onClick: () => { plan.clips.splice(i - 1, 0, plan.clips.splice(i, 1)[0]); changed(); } }, icon("up", 14)),
          h("button", { class: "btn btn-icon btn-sm btn-ghost", title: "Ниже", "aria-label": "Ниже", disabled: i === lay.length - 1, onClick: () => { plan.clips.splice(i + 1, 0, plan.clips.splice(i, 1)[0]); changed(); } }, icon("down", 14)),
          h("button", { class: "btn btn-icon btn-sm btn-ghost btn-danger", title: "Убрать из монтажа", "aria-label": "Убрать из монтажа", onClick: () => { plan.clips.splice(i, 1); changed(); } }, icon("trash", 14))),
        h("div", { class: "note row" }, num("src_in"), h("span", { class: "dim" }, "–"), num("src_out"),
          h("input", { class: "input input-sm", placeholder: t("pn_clip_note"), value: c.note || "", "aria-label": t("pn_clip_note"), onInput: (e) => { c.note = e.target.value; changed(); } })));
    }) : h("div", { class: "msg" }, icon("info", 16), h("span", {}, t("pn_no_clips")));

    const markers = (plan.markers ||= []).map((mk, i) => h("div", { class: "row", style: { gap: "6px" } },
      h("input", { class: "input input-sm", type: "number", step: "0.01", min: "0", value: mk.time, style: { width: "74px" }, "aria-label": "Time", onChange: (e) => { mk.time = Math.max(0, +e.target.value || 0); changed(); } }),
      h("input", { class: "input input-sm grow", value: mk.name || "", placeholder: t("pn_marker_name"), "aria-label": t("pn_marker_name"), onInput: (e) => { mk.name = e.target.value; changed(); } }),
      h("select", { class: "select input-sm", style: { width: "92px" }, "aria-label": "Цвет", onChange: (e) => { mk.color = e.target.value; changed(); } }, Object.keys(COLORS).map((c) => h("option", { value: c, selected: c === (mk.color || "yellow") }, c))),
      h("button", { class: "btn btn-icon btn-sm btn-ghost btn-danger", "aria-label": "Удалить маркер", onClick: () => { plan.markers.splice(i, 1); changed(); } }, icon("close", 13))));

    const warnMarkers = () => {
      let n = 0;
      for (const msg of rep?.warnings || []) {
        const g = /клип (\d+)/.exec(msg); const item = g && lay[+g[1] - 1];
        if (!item) continue;
        plan.markers.push({ time: round(item.start), color: "yellow", name: "проверить", comment: msg.replace(/^клип \d+ \([^)]*\): /, "") }); n++;
      }
      n ? (changed(), toast(`Маркеров добавлено: ${n}`)) : toast("Предупреждений с привязкой к клипам нет.");
    };
    const seamMarkers = () => {
      lay.slice(1).forEach(({ c, start }, i) => plan.markers.push({ time: round(start), color: "blue", name: `клип ${i + 2}`, comment: c.note || "" }));
      lay.length > 1 ? changed() : toast("Для стыков нужно хотя бы два клипа.");
    };

    const fmtPlanMsg = (m) => {
      if (!isEn) return m;
      return String(m)
        .replace(/^клип (\d+)/i, "Clip $1")
        .replace(/кадр (\d+×\d+) не равен (\d+×\d+) — будет масштабирование/gi, "frame $1 differs from $2 — will scale")
        .replace(/кадр (\d+x\d+) не равен (\d+x\d+) — будет масштабирование/gi, "frame $1 differs from $2 — will scale")
        .replace(/будет масштабирование/gi, "will scale")
        .replace(/не равен/gi, "differs from")
        .replace(/кадр /gi, "frame ")
        .replace(/начало режет слово/gi, "in-point cuts mid-word")
        .replace(/конец режет слово/gi, "out-point cuts mid-word")
        .replace(/найдёт ближайшую паузу/gi, "finds nearest pause")
        .replace(/короткий клип/gi, "short clip")
        .replace(/рез на середине слова/gi, "cut mid-word")
        .replace(/обрывает слово/gi, "cuts mid-word")
        .replace(/начинается посреди слова/gi, "starts mid-word")
        .replace(/заканчивается посреди слова/gi, "ends mid-word")
        .replace(/перекрывается с/gi, "overlaps with")
        .replace(/повтор отрезка/gi, "duplicate segment")
        .replace(/выходит за пределы/gi, "out of bounds")
        .replace(/тёмный кадр/gi, "dark frame")
        .replace(/размытый кадр/gi, "blurry frame")
        .replace(/нет файла/gi, "file missing")
        .replace(/fps файла ([\d.]+)\s*(?:не равен|[≠!=]+)\s*(?:fps\s*)?плана ([\d.]+),?\s*Premiere пересчитает кадры/gi, "source $1 fps differs from plan $2 fps — NLE will conform")
        .replace(/клип начинается с паузы ([\d.]+)\s*с/gi, "clip starts with $1s pause")
        .replace(/клип заканчивается паузой ([\d.]+)\s*с/gi, "clip ends with $1s pause")
        .replace(/(\d+)% клипа почти тишина/gi, "$1% of clip is near-silence")
        .replace(/начало клипа сразу после джамп-кат на ([\d.]+)\s*с/gi, "clip starts right after jump cut at $1s")
        .replace(/внутри клипа джамп-кат на ([\d.]+)\s*с/gi, "jump cut inside clip at $1s")
        .replace(/у файла переменный fps, возможен сдвиг синхронизации; лучше сначала сконвертировать в постоянный/gi, "variable fps source — sync drift possible")
        .replace(/в файле нет звука, audio=true ничего не даст/gi, "file has no audio track")
        .replace(/дорожка ([^:]+): клипы накладываются, ([\d.–-]+) и ([\d.–-]+)/gi, "track $1: overlapping clips ($2 and $3)")
        .replace(/файла ([\d.]+)/gi, "source $1")
        .replace(/плана ([\d.]+)/gi, "plan $1")
        .replace(/пересчитает кадры/gi, "will conform frames")
        .replace(/ к\/с/g, " fps")
        .replace(/ с(?=$|[\s.,;)])/g, "s");
    };
    const items = [];
    for (const m of rep?.errors || []) items.push(h("div", { class: "li e" }, icon("err", 15), h("span", {}, fmtPlanMsg(m))));
    for (const m of rep?.warnings || []) items.push(h("div", { class: "li w" }, icon("warn", 15), h("span", {}, fmtPlanMsg(m))));

    const exportBtn = h("button", { class: "btn btn-primary", disabled: !lay.length }, icon("export", 16), t("pn_export_xml"));
    exportBtn.addEventListener("click", async () => {
      exportBtn.disabled = true;                      // кнопку держим в переменной: у события после await currentTarget уже null
      try {
        const r = await post("/api/plans/export", { plan, name: plan.name });
        toast(`XML: ${r.path}`, "info", 9000, { label: t("pn_open_folder"), fn: () => post("/api/open-folder", {}).catch(fail) });
      } catch (err) { fail(err); await validatePlan(); }
      exportBtn.disabled = !lay.length;
    });

    clear(root,
      h("div", { class: "stack" }, nameIn, h("div", { class: "row" }, h("div", { class: "grow" }, fps), h("div", { class: "grow" }, size))),
      h("div", { class: "card" },
        h("div", { class: "row" }, h("h3", { class: "grow" }, icon("scissors", 16), `${lay.length} ${t("pn_clips_word")}`), h("span", { class: "tc", style: { fontSize: "26px" } }, fmtT(total))),
        h("div", { class: "tl", "aria-hidden": "true" }, lay.map(({ start, end }) => h("i", { style: { flex: `${Math.max(end - start, 0.05)} 1 0` } })))),
      h("div", { class: "stack" }, clips),
      h("div", { class: "card" },
        h("h3", {}, icon("flag", 16), t("pn_markers")),
        h("p", { class: "muted", style: { margin: 0, fontSize: "12.5px" } }, t("pn_markers_desc")),
        markers.length ? h("div", { class: "stack" }, markers) : null,
        h("div", { class: "row", style: { flexWrap: "wrap" } },
          h("button", { class: "btn btn-sm", onClick: () => { plan.markers.push({ time: 0, color: "yellow", name: "", comment: "" }); changed(); } }, icon("plus", 13), t("pn_add_marker")),
          h("button", { class: "btn btn-sm", onClick: warnMarkers, disabled: !(rep?.warnings || []).length }, t("pn_warn_markers")),
          h("button", { class: "btn btn-sm", onClick: seamMarkers, disabled: lay.length < 2 }, t("pn_seam_markers")))),
      h("div", { class: "card" },
        h("div", { class: "row" }, h("h3", { class: "grow" }, icon(rep ? (rep.ok ? "check" : "err") : "info", 16), rep ? (rep.ok ? t("pn_plan_ok") : `Errors: ${rep.errors.length}`) : t("pn_check_title")),
          rep && rep.warnings.length ? h("span", { class: "chip warn" }, `${rep.warnings.length}`) : null,
          h("button", { class: "btn btn-sm", onClick: validatePlan }, icon("refresh", 13), t("pn_check_btn"))),
        items.length ? h("div", { class: "report" }, items) : h("p", { class: "muted", style: { margin: 0, fontSize: "12.5px" } }, rep ? t("pn_no_issues") : t("pn_auto_check"))),
      h("div", { class: "row" }, exportBtn, h("span", { class: "dim grow", style: { fontSize: "12px" } }, t("pn_export_hint"))));
  }

  on("plan", () => { render(); validateSoon(); }); on("plan-local", render); on("report", render);
  render();
}
