// Вкладка «О видео»: что найдено, как прошёл анализ, пересчёт, очистка, удаление.

import { get, post, patch, del } from "./api.js";
import { S, on, emit, ensure, dropCache, refreshMedia, toast, fail } from "./state.js";
import { h, clear, icon, fmtDur, fmtBytes, fmtT, meter } from "./util.js";
import { confirmBox } from "./modals.js";
import { getLang, t, fmtTransition, fmtSound } from "./i18n.js";

const stageLabel = (key) => t(`st_${key}`, key);
const humanize = (msg) => msg && msg.replace(/стадия (\w+)/, (_, s) => `${stageLabel(s)}`);

export function mountAboutTab(root) {
  let lastSig = "", drawn = "";
  async function render() {
    const id = S.sel, m = id && S.byId[id];
    const want = `${id}:${m?.job?.id}:${m?.job?.status}:${Math.round((m?.job?.progress || 0) * 20)}:${m?.exists}`;
    if (want === drawn) return;                     // ничего не изменилось: не пересобираем вкладку на каждом опросе
    drawn = want;
    if (!m) { clear(root, h("div", { class: "card" }, h("h3", {}, icon("info", 16), t("no_video_selected")), h("p", { class: "muted", style: { margin: 0 } }, t("select_video_hint")))); return; }
    const sig = `${id}:${m.job?.id}:${m.job?.status}`;
    if (sig !== lastSig) { lastSig = sig; dropCache(id); }
    let d;
    try { d = await ensure("detail", id); } catch (e) { clear(root, h("div", { class: "msg err" }, icon("err", 16), e.message)); return; }
    if (id !== S.sel) return;
    const job = m.job;
    const kv = (rows) => h("dl", { class: "kv" }, rows.filter(Boolean).flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
    const pct = (x) => `${Math.round(x * 100)}%`;

    const stages = job ? job.stages.map((s) => h("div", { class: "stage" },
      s.status === "running" ? meter() : s.status === "error" ? icon("err", 14) : s.status === "done" || s.status === "cached" ? icon("check", 14) : h("span", { class: "dot", style: { margin: "0 3px", opacity: s.status === "skipped" ? 0.4 : 1 } }),
      h("span", { title: s.error || "" }, stageLabel(s.stage), s.status === "skipped" && h("span", { class: "dim" }, ` · ${humanize(s.error) || "skip"}`), s.status === "cached" && h("span", { class: "dim" }, " · cache")),
      h("span", { class: "s" }, s.seconds != null ? `${s.seconds.toFixed(1)} s` : s.status === "pending" ? "…" : ""))) : [];

    const blocks = [];
    if (d.speech) blocks.push(h("div", { class: "card" }, h("h3", {}, icon("quote", 16), t("speech")), kv([
      [t("share"), `${pct(d.speech.share)} (${fmtDur(d.speech.seconds)})`], d.speech.languages && [t("languages"), d.speech.languages.map((l) => `${l.lang.toUpperCase()} ${pct(l.share)}`).join(", ") || "—"], d.speech.words != null && [t("words"), d.speech.words]])));
    const isEn = getLang() === "en";
    if (d.shots) blocks.push(h("div", { class: "card" }, h("h3", {}, icon("film", 16), t("shots")), kv([[t("total"), d.shots.count], [t("median_len"), `${d.shots.median.toFixed(1)} s`]]),
      d.shots.transitions.length ? h("div", { class: "badges" }, d.shots.transitions.map((tr) => h("span", { class: "badge" }, `${fmtTransition(tr.kind, tr.ru)} ${tr.count}`))) : null));
    if (d.sound || d.rhythm || d.loudness || d.motion) blocks.push(h("div", { class: "card" }, h("h3", {}, icon("wave", 16), t("sound_rhythm")), kv([
      d.rhythm && [t("tempo"), d.rhythm.bpm ? `≈ ${Math.round(d.rhythm.bpm)} BPM` : "—"],
      d.loudness && [t("loudness"), `${d.loudness.mean.toFixed(0)} dB`], d.motion && [t("motion"), isEn ? (d.motion.mean < 0.02 ? "low" : d.motion.mean < 0.06 ? "medium" : "high") : d.motion.word]]),
      d.sound?.length ? h("div", { class: "badges" }, d.sound.map((e) => h("span", { class: "badge" }, icon("speaker", 12), `${fmtSound(e)} ${fmtDur(e.seconds)}`))) : null));
    if (d.objects?.length) blocks.push(h("div", { class: "card" }, h("h3", {}, icon("box", 16), t("objects")),
      h("div", { class: "badges" }, d.objects.map((o) => h("span", { class: "badge" }, `${isEn ? o.label : o.ru} (${o.shots})`)))));

    const stale = m.stale_stages || [];
    const tagInput = h("input", { class: "input input-sm", placeholder: t("new_tag_ph"), style: { maxWidth: "150px" },
      onKeydown: async (e) => {
        if (e.key !== "Enter") return;
        const val = tagInput.value.trim();
        if (!val) return;
        try { await post(`/api/media/${id}/tags`, { name: val }); tagInput.value = ""; dropCache(id); drawn = ""; await refreshMedia(); render(); } catch (err) { fail(err); }
      } });
    const noteArea = h("textarea", { class: "input", rows: 2, placeholder: t("note_ph"), style: { height: "auto", padding: "8px 10px", resize: "vertical" } }, m.notes || "");
    const langSel = h("select", { class: "select input-sm", style: { width: "auto" }, onChange: async (e) => {
      try {
        const r = await patch(`/api/media/${id}`, { language: e.target.value });
        toast(r.invalidated_stages?.length ? "ASR invalidated" : t("settings_saved"));
        dropCache(id); drawn = ""; await refreshMedia();
      } catch (err) { fail(err); }
    } },
      h("option", { value: "auto", selected: m.language === "auto" }, "Auto"),
      h("option", { value: "ru", selected: m.language === "ru" }, "Русский"),
      h("option", { value: "en", selected: m.language === "en" }, "English"));
    const selectedStages = new Set();
    const stageKeys = ["audio16k", "proxy", "vad", "asr", "shots", "embed", "audio_events", "beats", "loudness", "motion", "objects", "quality"];
    const stageChecks = stageKeys.map((key) =>
      h("label", {}, h("input", { type: "checkbox", onChange: (e) => { if (e.target.checked) selectedStages.add(key); else selectedStages.delete(key); } }), stageLabel(key)));
    const diskSpan = h("span", { class: "muted" }, m.derived_bytes ? fmtBytes(m.derived_bytes) : "—");
    const relinkInput = h("input", { class: "input input-sm", placeholder: t("relink_ph"), spellcheck: "false" });

    clear(root,
      h("div", { class: "card" },
        h("h3", {}, icon("film", 16), h("span", { class: "trunc", title: m.path }, m.name)),
        kv([[t("duration"), h("span", { class: "tc" }, fmtT(m.duration, 1))], m.width && [t("frame_info"), `${m.width}×${m.height}, ${m.fps?.toFixed(2).replace(/\.?0+$/, "")} fps`],
          [t("audio"), m.audio ? t("yes") : t("no")], [t("speech_lang"), langSel], [t("status"), (m.status || "active") === "archived" ? t("status_archived") : t("status_active")]]),
        h("div", { class: "dim trunc", style: { fontSize: "11.5px" }, title: m.path }, m.path)),
      !m.exists && h("div", { class: "card" },
        h("h3", {}, icon("link", 16), t("relink_title")),
        relinkInput,
        h("button", { class: "btn btn-sm btn-primary", onClick: async () => {
          try { await post(`/api/media/${id}/relink`, { new_path: relinkInput.value }); toast("OK"); dropCache(id); drawn = ""; await refreshMedia(); } catch (e) { fail(e); }
        } }, t("relink_btn"))),
      stale.length ? h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, `${t("stale")}: ${stale.map(stageLabel).join(", ")}.`)) : null,
      d.warnings.length ? h("div", { class: "stack" }, d.warnings.map((w) => h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, w)))) : null,
      h("div", { class: "card" },
        h("h3", {}, icon("flag", 15), t("tags_and_note")),
        h("div", { class: "tag-list" },
          ...(m.tags || []).map((tg) => h("span", { class: "tag-pill" }, tg.name,
            h("button", { title: t("remove"), onClick: async () => { try { await del(`/api/media/${id}/tags?name=${encodeURIComponent(tg.name)}`); dropCache(id); drawn = ""; await refreshMedia(); } catch (e) { fail(e); } } }, "×"))),
          tagInput),
        noteArea,
        h("div", { class: "row" },
          h("button", { class: "btn btn-sm", onClick: async () => { try { await patch(`/api/media/${id}`, { notes: noteArea.value }); toast(t("settings_saved")); } catch (e) { fail(e); } } }, t("save_note")),
          h("button", { class: "btn btn-sm btn-ghost", onClick: async () => {
            const next = (m.status || "active") === "archived" ? "active" : "archived";
            try { await patch(`/api/media/${id}`, { status: next }); toast(next === "archived" ? t("status_archived") : t("status_active")); drawn = ""; await refreshMedia(); } catch (e) { fail(e); }
          } }, (m.status || "active") === "archived" ? t("from_archive") : t("to_archive")))),
      ...blocks,
      h("div", { class: "card" }, h("div", { class: "row" }, h("h3", { class: "grow" }, icon("clock", 16), t("analysis")),
        job && h("span", { class: "chip" + (job.status === "done" ? " on" : job.status === "done_with_errors" ? " warn" : "") }, job.status)),
        job ? h("div", { class: "stages" }, stages) : h("p", { class: "muted", style: { margin: 0 } }, "—"),
        h("details", {}, h("summary", { class: "dim", style: { cursor: "pointer", fontSize: "12px" } }, t("selective_recompute")),
          h("div", { class: "stage-checks", style: { marginTop: "8px" } }, stageChecks),
          h("div", { class: "row", style: { marginTop: "8px" } },
            h("button", { class: "btn btn-sm", onClick: async () => {
              if (!selectedStages.size) return;
              try { await post(`/api/media/${id}/reanalyze`, { only_stages: [...selectedStages], force: true }); dropCache(id); drawn = ""; await refreshMedia(); } catch (e) { fail(e); }
            } }, t("recompute_selected")),
            h("button", { class: "btn btn-sm btn-ghost", onClick: async () => {
              try { await post(`/api/media/${id}/reanalyze`, { missing_only: true }); dropCache(id); drawn = ""; await refreshMedia(); } catch (e) { fail(e); }
            } }, t("recompute_missing"))))),
      d.excluded_count > 0 && h("div", { class: "card" }, h("div", { class: "row" },
        h("span", { class: "grow dim", style: { fontSize: "12.5px" } }, `${t("excluded_n")} ${d.excluded_count}`),
        h("button", { class: "btn btn-sm", onClick: async () => { try { await del(`/api/media/${id}/exclusions`); dropCache(id); drawn = ""; render(); } catch (e) { fail(e); } } }, t("reset_exclusions")))),
      h("div", { class: "card" }, h("div", { class: "row" },
        h("span", { class: "grow dim", style: { fontSize: "12.5px" } }, t("derived_size"), " ", diskSpan),
        h("button", { class: "btn btn-sm", onClick: async () => { try { const r = await get(`/api/media/${id}/disk-usage`); diskSpan.textContent = fmtBytes(r.total_bytes); } catch (e) { fail(e); } } }, t("calculate")))),
      h("div", { class: "row", style: { flexWrap: "wrap" } },
        h("button", { class: "btn", onClick: async () => { try { await post(`/api/media/${id}/reanalyze`, {}); dropCache(id); lastSig = ""; drawn = ""; await refreshMedia(); } catch (e) { fail(e); } } }, icon("refresh", 15), t("recompute")),
        h("button", { class: "btn", onClick: async () => { try { const r = await post("/api/system/clear-cache", { media_id: id }); toast(fmtBytes(r.freed)); } catch (e) { fail(e); } } }, t("clear_frame_cache")),
        h("button", { class: "btn btn-danger", onClick: async () => {
          if (!(await confirmBox(t("remove_from_lib"), m.name, t("remove")))) return;
          try { const r = await del(`/api/media/${id}`); S.sel = null; dropCache(id); await refreshMedia(); emit("sel"); toast(fmtBytes(r.freed)); } catch (e) { fail(e); }
        } }, icon("trash", 15), t("remove_from_lib"))));
  }
  on("sel", render); on("media", render); render();
}
