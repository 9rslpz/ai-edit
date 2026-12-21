// Лента: запросы пользователя и ответы-карточки.
// Использует keyed-reconcile (util.js), единый пул canvas (signal.js) и очередь миниатюр (thumbLoader.js),
// поэтому Dismiss одной карточки или сортировка не пересоздают остальную ленту и не оставляют утечек.

import { post } from "./api.js";
import { S, on, emit, ensure, saveUi, toast, fail } from "./state.js";
import { h, clear, reconcileKeyed, icon, fmtT, highlight, meter } from "./util.js";
import { drawMiniStrip, watch } from "./signal.js";
import { observeThumb } from "./thumbLoader.js";
import { seekTo, setRange } from "./player.js";
import { addClip } from "./plan.js";
import { openAddModal } from "./modals.js";
import { t, fmtTransition, fmtObj, fmtSound, fmtMotion, fmtScoreText, fmtHitTitle } from "./i18n.js";

const KIND = { all: ["mode_all", "search"], frame: ["mode_frame", "frame"], speech: ["mode_speech", "quote"], sound: ["mode_sound", "speaker"], object: ["mode_object", "box"], highlight: ["mode_highlight", "spark"] };
let uid = 0;

function hitKey(hit) {
  return (hit._uid ||= `${hit.kind}:${hit.media_id}:${hit.start}:${hit.end}:${hit.frame_time ?? ""}`);
}

function miniStrip(hit) {
  const canvas = h("canvas", { class: "strip", title: t("strip_tip"), "aria-label": t("strip_tip") });
  const pad = Math.max(1.5, (hit.end - hit.start) * 0.9);
  const draw = () => drawMiniStrip(canvas, hit.media_id, S.signalsMini[hit.media_id], {
    t0: Math.max(0, hit.start - pad), t1: hit.end + pad,
    range: { in: hit.start, out: hit.end }, mark: hit.kind === "frame" ? hit.frame_time : null,
  });
  ensure("signalsMini", hit.media_id).then(() => {
    if (canvas.isConnected) watch(canvas, draw);
  }).catch(() => {});
  return canvas;
}

function posBar(hit) {
  const dur = S.byId[hit.media_id]?.duration;
  if (!dur || dur <= 0) return null;
  const left = Math.min(99, Math.max(0, (hit.start / dur) * 100));
  const width = Math.max(0.8, Math.min(100 - left, ((hit.end - hit.start) / dur) * 100));
  return h("div", { class: "hit-pos", title: `${t("pos_tip")}: ${fmtT(hit.start)} / ${fmtT(dur, 0)}` },
    h("i", { style: { left: `${left.toFixed(2)}%`, width: `${width.toFixed(2)}%` } }));
}

function noteFor(hit, turn) {
  if (hit.kind === "speech") return `«${hit.text.slice(0, 60)}»`;
  if (hit.kind === "highlight") return hit.parts.filter((p) => p.value > 0).slice(0, 2).map((p) => p.title).join(", ");
  const lbl = fmtHitTitle(hit);
  if (lbl && turn.query && lbl.toLowerCase() === turn.query.toLowerCase()) return lbl.slice(0, 70);
  return [lbl, turn.query].filter(Boolean).join(": ").slice(0, 70);
}

function hitView(hit, turn) {
  const badges = [];
  const b = hit.brief;
  if (b) {
    if (hit.transition && hit.transition !== "start") badges.push(h("span", { class: "badge" }, icon("scissors", 12), fmtTransition(hit.transition, hit.transition_ru)));
    else if (!hit.transition && hit.transition_ru && hit.transition_ru !== "начало") badges.push(h("span", { class: "badge" }, icon("scissors", 12), hit.transition_ru));
    for (const o of b.objects.slice(0, 3)) badges.push(h("span", { class: "badge" }, icon("box", 12), fmtObj(o)));
    for (const e of b.sound.slice(0, 2)) badges.push(h("span", { class: "badge" }, icon("speaker", 12), `${fmtSound(e)} ${Math.round(e.prob * 100)}%`));
    if (b.motion) badges.push(h("span", { class: "badge" }, icon("wave", 12), `${t("motion_prefix")}: ${fmtMotion(b.motion)}`));
    if (b.unconfirmed) badges.push(h("span", { class: "badge warn", title: t("unconfirmed_cut") }, icon("warn", 12), t("unconfirmed_cut")));
  }
  const body = [
    h("div", { class: "top" },
      h("span", { class: "title" }, fmtHitTitle(hit)),
      h("span", { class: "range-t tc" }, `${fmtT(hit.start)} – ${fmtT(hit.end)}`),
      hit.weak && h("span", { class: "chip warn", title: t("weak_match") }, t("weak_match")),
      h("span", { class: "score" }, fmtScoreText(hit))),
    h("div", { class: "vname trunc" }, hit.media_name),
  ];
  if (hit.kind === "speech") body.push(h("div", { class: "quote" }, highlight(hit.text, turn.query)));
  else if (hit.kind === "frame" && b?.speech?.text) body.push(h("div", { class: "quote" }, b.speech.text));
  if (hit.kind === "highlight") {
    if (hit.text) body.push(h("div", { class: "quote" }, hit.text));
    const max = Math.max(0.5, ...hit.parts.map((p) => Math.abs(p.value)));
    body.push(h("div", { class: "parts" }, hit.parts.map((p) => h("div", { class: "part" + (p.value < 0 ? " neg" : "") },
      h("span", {}, p.title, p.detail && h("span", { class: "dim" }, " " + p.detail)),
      h("div", { class: "bar" }, h("i", { style: { left: "0", width: `${Math.min(100, (Math.abs(p.value) / max) * 100)}%` } })),
      h("span", { class: "v" }, (p.value > 0 ? "+" : "−") + Math.abs(p.value).toFixed(2))))));
  }
  if (badges.length) body.push(h("div", { class: "badges" }, badges));
  body.push(miniStrip(hit));
  const pb = posBar(hit);
  if (pb) body.push(pb);
  body.push(h("div", { class: "acts" },
    h("button", { class: "btn btn-sm btn-primary", onClick: (e) => { e.stopPropagation(); addClip({ media_id: hit.media_id, start: hit.start, end: hit.end, note: noteFor(hit, turn) }).catch(fail); } }, icon("plus", 13), t("to_plan")),
    h("button", { class: "btn btn-sm", onClick: (e) => { e.stopPropagation(); open(hit, true); } }, icon("play", 12), t("watch")),
    h("button", { class: "btn btn-sm btn-ghost btn-danger", style: { marginLeft: "auto" }, title: t("dismiss_tip"), onClick: async (e) => {
      e.stopPropagation();
      try {
        await post(`/api/media/${hit.media_id}/exclusions`, { kind: hit.kind || turn.kind, start: hit.start, end: hit.end, frame_time: hit.frame_time, query: turn.query || "" });
        turn.items = turn.items.filter((x) => x !== hit);
        saveUi();
        emit("turn:hits", turn.id);
      } catch (err) { fail(err); }
    } }, icon("close", 12), t("dismiss_hit"))));

  let img = null;
  if (hit.thumb) {
    img = h("img", { alt: "", decoding: "async" });
    observeThumb(img, hit.thumb);
  }
  return h("div", { class: "hit", role: "button", tabindex: 0, onClick: () => open(hit, false), onKeydown: (e) => { if (e.key === "Enter") open(hit, false); } },
    h("div", { class: "pic" }, img, h("span", { class: "t tc" }, fmtT(hit.frame_time ?? hit.start))),
    h("div", { class: "body" }, body));
}

function open(hit, play) {
  setRange(hit.media_id, hit.start, hit.end);
  seekTo(hit.media_id, hit.kind === "highlight" ? hit.start : hit.frame_time ?? hit.start, { play }).catch(fail);
}

function sortedItems(turn) {
  const mode = turn.sort || "time";
  if (mode === "score") return turn.items;
  return [...turn.items].sort((a, b) => a.media_id.localeCompare(b.media_id) || a.start - b.start);
}

function renderTimelineBar(box, items) {
  if (!items.length) { clear(box); return; }
  const mids = [...new Set(items.map((x) => x.media_id))];
  if (mids.length !== 1) { clear(box); return; }
  const dur = S.byId[mids[0]]?.duration;
  if (!dur || dur <= 0) { clear(box); return; }
  clear(box, h("div", { class: "turn-tl", title: t("pos_tip") },
    ...items.map((it) => {
      const left = Math.min(99, Math.max(0, (it.start / dur) * 100));
      const width = Math.max(0.6, Math.min(100 - left, ((it.end - it.start) / dur) * 100));
      return h("button", {
        class: "tick",
        style: { left: `${left.toFixed(2)}%`, width: `${width.toFixed(2)}%` },
        title: `${fmtT(it.start)} – ${fmtT(it.end)} (${fmtScoreText(it)})`,
        onClick: () => open(it, true),
      });
    }),
    h("div", { class: "ends" }, h("span", { class: "tc" }, "0:00"), h("span", { class: "tc" }, fmtT(dur, 0)))));
}

function createTurnView(turn) {
  const [labelKey, ic] = KIND[turn.kind];
  const q = h("div", { class: "turn-q" }, h("span", { class: "chip on" }, icon(ic, 12), t(labelKey)), turn.query && h("span", { class: "q" }, turn.query),
    h("span", { class: "chip plain" }, turn.scopeName));
  const body = h("div", { style: { display: "grid", gap: "10px" } });
  const el = h("article", { class: "turn", dataset: { id: turn.id } }, q, body);
  el._turn = turn;
  el._body = body;
  el._hitsBox = null;
  el._tlBox = null;
  el._headCount = null;
  el._sortBtn = null;
  el._statusRendered = null;
  updateTurnView(el, turn);
  return el;
}

function updateTurnView(el, turn) {
  el._turn = turn;
  const body = el._body;
  if (turn.status === "loading") {
    el._statusRendered = "loading";
    el._hitsBox = null;
    clear(body, turn.note && h("div", { class: "msg" }, meter(), h("span", {}, turn.note)), h("div", { class: "skeleton" }), h("div", { class: "skeleton", style: { opacity: ".6" } }));
    return;
  }
  if (turn.status === "error") {
    el._statusRendered = "error";
    el._hitsBox = null;
    clear(body, h("div", { class: "msg err" }, icon("err", 18), h("div", {}, h("div", {}, turn.error),
      h("div", { class: "row", style: { marginTop: "8px" } }, h("button", { class: "btn btn-sm", onClick: () => runTurn({ ...turn, retry: turn.id }) }, icon("refresh", 13), t("retry"))))));
    return;
  }

  const list = sortedItems(turn);
  const n = list.length;
  const mode = turn.sort || "time";

  if (el._statusRendered !== "done" || !el._hitsBox) {
    el._statusRendered = "done";
    el._headCount = h("span", {});
    el._sortBtn = h("button", { class: "chip", onClick: () => {
      turn.sort = (turn.sort || "time") === "time" ? "score" : "time";
      saveUi();
      emit("turn:hits", turn.id);
    } });
    el._tlBox = h("div");
    el._hitsBox = h("div", { class: "hits" });
    el._emptyBox = h("div");
    clear(body,
      h("div", { class: "turn-head" }, el._headCount, h("span", { class: "dim" }, `${(turn.ms / 1000).toFixed(1)} s`),
        el._sortBtn,
        h("span", { class: "spacer" }), h("button", { class: "btn btn-icon btn-sm btn-ghost", title: t("remove_from_feed"), "aria-label": t("remove_from_feed"), onClick: () => {
          S.turns = S.turns.filter((x) => x.id !== turn.id);
          saveUi();
          emit("turns");
        } }, icon("close", 13))),
      turn.missing?.length ? h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, "Missing: ", h("b", {}, turn.missing.join(", ")))) : null,
      el._tlBox,
      el._hitsBox,
      el._emptyBox);
  }

  el._headCount.textContent = n ? `${t("found_n")} ${n}` : t("nothing_found");
  el._sortBtn.hidden = n <= 1;
  el._sortBtn.className = "chip" + (mode === "time" ? " on" : "");
  clear(el._sortBtn, icon("clock", 11), mode === "time" ? t("sort_by_time") : t("sort_by_score"));

  renderTimelineBar(el._tlBox, list);
  reconcileKeyed(el._hitsBox, list, hitKey, (it) => hitView(it, turn));
  el._hitsBox.hidden = !n;
  if (n) {
    clear(el._emptyBox);
  } else {
    clear(el._emptyBox, h("div", { class: "msg" }, icon("info", 18), h("span", {}, emptyHint(turn))));
  }
}

function emptyHint(turn) {
  return ({ all: t("no_frame_hit"), speech: t("no_speech_hit"), sound: t("no_sound_hit"),
    object: t("no_object_hit"), frame: t("no_frame_hit"), highlight: t("no_hl_hit") })[turn.kind];
}

export async function runTurn(spec) {
  const kind = spec.kind, query = (spec.query || "").trim();
  const scope = spec.scope !== undefined ? spec.scope : S.scope;
  const scopeName = scope ? (S.byId[scope]?.name || scope) : t("all_videos_scope");
  const turn = spec.retry ? S.turns.find((x) => x.id === spec.retry) : null;
  const turnObj = turn || { id: ++uid + Date.now(), kind, query, scope, scopeName };
  Object.assign(turnObj, { status: "loading", error: null, items: [], note: null });
  if (!turn) S.turns.push(turnObj);
  emit("turns", { scrollEnd: true });
  const t0 = performance.now();
  const slow = setTimeout(() => { if (turnObj.status === "loading") { turnObj.note = t("loading"); emit("turn:hits", turnObj.id); } }, 1800);
  const f = spec.filters || S.filters;
  try {
    let r;
    if (kind === "highlight") {
      const target = scope || S.sel;
      if (!target) throw new Error(t("select_video_hint"));
      turnObj.scopeName = S.byId[target]?.name || target;
      r = await post("/api/highlights", { media_id: target, query: query || null, weights: Object.keys(f.weights).length ? f.weights : null, top_k: f.top_k, min_len: f.min_len, max_len: f.max_len });
      turnObj.missing = r.missing;
    } else {
      r = await post("/api/search", { kind, query, media_id: scope, top_k: f.top_k, min_prob: f.min_prob });
    }
    turnObj.items = r.items; turnObj.status = "done"; turnObj.ms = performance.now() - t0;
  } catch (e) {
    turnObj.status = "error"; turnObj.error = e.message;
  } finally { clearTimeout(slow); }
  saveUi(); emit("turn:hits", turnObj.id, { scrollEnd: true });
}

export function mountFeed(root, wrap) {
  function hero() {
    if (!S.media.length) {
      return h("section", { class: "hero" },
        h("h1", {}, t("hero_empty_title")),
        h("p", {}, t("hero_empty_desc")),
        h("div", { class: "dropzone", id: "dz" }, h("div", { class: "muted" }, t("hero_empty_drop")),
          h("button", { class: "btn btn-primary", onClick: () => openAddModal() }, icon("plus", 16), t("add_video"))));
    }
    const fill = (mode, text) => () => { S.mode = mode; saveUi(); emit("mode"); emit("compose", text); };
    return h("section", { class: "hero" },
      h("h1", {}, t("hero_title")),
      h("p", {}, t("hero_desc")),
      h("div", { class: "starters" },
        h("button", { class: "starter", onClick: fill("frame", "two people walking") }, h("b", {}, t("st_frame_t")), h("span", {}, t("st_frame_d"))),
        h("button", { class: "starter", onClick: fill("sound", "laughter") }, h("b", {}, t("st_sound_t")), h("span", {}, t("st_sound_d"))),
        h("button", { class: "starter", onClick: fill("speech", "") }, h("b", {}, t("st_speech_t")), h("span", {}, t("st_speech_d"))),
        h("button", { class: "starter", onClick: () => runTurn({ kind: "highlight", query: "" }) }, h("b", {}, t("st_hl_t")), h("span", {}, t("st_hl_d")))));
  }

  let showingHero = false;
  function render(info) {
    if (!S.turns.length) {
      showingHero = true;
      clear(root, hero());
      return;
    }
    if (showingHero) {
      showingHero = false;
      clear(root);
    }
    reconcileKeyed(root, S.turns, (tr) => tr.id, createTurnView, updateTurnView);
    if (info?.scrollEnd && wrap) requestAnimationFrame(() => wrap.scrollTo({ top: wrap.scrollHeight, behavior: "smooth" }));
  }

  let heroHasMedia = !!S.media.length;
  on("turns", render);
  on("turn:hits", (turnId, info) => {
    const el = [...root.children].find((c) => c._key === turnId);
    if (el && el._turn) {
      updateTurnView(el, el._turn);
      if (info?.scrollEnd && wrap) requestAnimationFrame(() => wrap.scrollTo({ top: wrap.scrollHeight, behavior: "smooth" }));
    } else {
      render(info);
    }
  });
  on("media", () => { if (!S.turns.length && heroHasMedia !== !!S.media.length) { heroHasMedia = !!S.media.length; render(); } });
  render();
}
