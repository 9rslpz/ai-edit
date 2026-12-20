// Вкладка «О видео»: что найдено, как прошёл анализ, пересчёт, очистка, удаление.

import { get, post, patch, del } from "./api.js";
import { S, on, emit, ensure, dropCache, refreshMedia, toast, fail } from "./state.js";
import { h, clear, icon, fmtDur, fmtBytes, fmtT, meter } from "./util.js";
import { confirmBox } from "./modals.js";

const STAGE_RU = { audio16k: "Аудио 16 кГц", proxy: "Прокси для анализа", vad: "Где есть речь", asr: "Расшифровка речи", shots: "Шоты и переходы", embed: "Смысл кадров",
  audio_events: "События звука", beats: "Ритм", loudness: "Громкость", motion: "Движение", objects: "Объекты в кадре", quality: "Качество кадра" };

// «не выполнена стадия audio16k» -> «не выполнена стадия: Аудио 16 кГц»
const humanize = (msg) => msg && msg.replace(/стадия (\w+)/, (_, s) => `стадия «${STAGE_RU[s] || s}»`);

export function mountAboutTab(root) {
  let lastSig = "", drawn = "";
  async function render() {
    const id = S.sel, m = id && S.byId[id];
    const want = `${id}:${m?.job?.id}:${m?.job?.status}:${Math.round((m?.job?.progress || 0) * 20)}:${m?.exists}`;
    if (want === drawn) return;                     // ничего не изменилось: не пересобираем вкладку на каждом опросе
    drawn = want;
    if (!m) { clear(root, h("div", { class: "card" }, h("h3", {}, icon("info", 16), "Видео не выбрано"), h("p", { class: "muted", style: { margin: 0 } }, "Выберите видео в библиотеке: здесь появятся сведения о нём и ход анализа."))); return; }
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
      h("span", { title: s.error || "" }, STAGE_RU[s.stage] || s.stage, s.status === "skipped" && h("span", { class: "dim" }, ` · ${humanize(s.error) || "пропущено"}`), s.status === "cached" && h("span", { class: "dim" }, " · из кеша")),
      h("span", { class: "s" }, s.seconds != null ? `${s.seconds.toFixed(1)} с` : s.status === "pending" ? "ждёт" : ""))) : [];

    const blocks = [];
    if (d.speech) blocks.push(h("div", { class: "card" }, h("h3", {}, icon("quote", 16), "Речь"), kv([
      ["Доля файла", `${pct(d.speech.share)} (${fmtDur(d.speech.seconds)})`], d.speech.languages && ["Языки", d.speech.languages.map((l) => `${l.lang.toUpperCase()} ${pct(l.share)}`).join(", ") || "речи нет"], d.speech.words != null && ["Слов", d.speech.words]])));
    if (d.shots) blocks.push(h("div", { class: "card" }, h("h3", {}, icon("film", 16), "Шоты"), kv([["Всего", d.shots.count], ["Медианная длина", `${d.shots.median.toFixed(1)} с`]]),
      d.shots.transitions.length ? h("div", { class: "badges" }, d.shots.transitions.map((t) => h("span", { class: "badge" }, `${t.ru} ${t.count}`))) : null));
    if (d.sound || d.rhythm || d.loudness || d.motion) blocks.push(h("div", { class: "card" }, h("h3", {}, icon("wave", 16), "Звук и ритм"), kv([
      d.rhythm && ["Темп", d.rhythm.bpm ? `≈ ${Math.round(d.rhythm.bpm)} BPM, сильных долей ${d.rhythm.downbeats}` : "ритмичной музыки нет"],
      d.loudness && ["Громкость", `в среднем ${d.loudness.mean.toFixed(0)} дБ`], d.motion && ["Движение", d.motion.word]]),
      d.sound?.length ? h("div", { class: "badges" }, d.sound.map((e) => h("span", { class: "badge" }, icon("speaker", 12), `${e.ru} ${fmtDur(e.seconds)}`))) : null));
    if (d.objects?.length) blocks.push(h("div", { class: "card" }, h("h3", {}, icon("box", 16), "Объекты"),
      h("div", { class: "badges" }, d.objects.map((o) => h("span", { class: "badge" }, `${o.ru}, шотов ${o.shots}`)))));

    const stale = m.stale_stages || [];
    const tagInput = h("input", { class: "input input-sm", placeholder: "Новый тег + Enter", style: { maxWidth: "150px" },
      onKeydown: async (e) => {
        if (e.key !== "Enter") return;
        const val = tagInput.value.trim();
        if (!val) return;
        try { await post(`/api/media/${id}/tags`, { name: val }); tagInput.value = ""; dropCache(id); drawn = ""; await refreshMedia(); render(); } catch (err) { fail(err); }
      } });
    const noteArea = h("textarea", { class: "input", rows: 2, placeholder: "Заметка к видео…", style: { height: "auto", padding: "8px 10px", resize: "vertical" } }, m.notes || "");
    const langSel = h("select", { class: "select input-sm", style: { width: "auto" }, onChange: async (e) => {
      try {
        const r = await patch(`/api/media/${id}`, { language: e.target.value });
        toast(r.invalidated_stages?.length ? "Язык обновлён (стадия речи помечена к пересчёту)" : "Язык обновлён");
        dropCache(id); drawn = ""; await refreshMedia();
      } catch (err) { fail(err); }
    } },
      h("option", { value: "auto", selected: m.language === "auto" }, "Авто"),
      h("option", { value: "ru", selected: m.language === "ru" }, "Русский"),
      h("option", { value: "en", selected: m.language === "en" }, "English"));
    const selectedStages = new Set();
    const stageChecks = Object.entries(STAGE_RU).map(([key, label]) =>
      h("label", {}, h("input", { type: "checkbox", onChange: (e) => { if (e.target.checked) selectedStages.add(key); else selectedStages.delete(key); } }), label));
    const diskSpan = h("span", { class: "muted" }, m.derived_bytes ? fmtBytes(m.derived_bytes) : "—");
    const relinkInput = h("input", { class: "input input-sm", placeholder: "Новый путь к перемещённому файлу", spellcheck: "false" });

    clear(root,
      h("div", { class: "card" },
        h("h3", {}, icon("film", 16), h("span", { class: "trunc", title: m.path }, m.name)),
        kv([["Длительность", h("span", { class: "tc" }, fmtT(m.duration, 1))], m.width && ["Кадр", `${m.width}×${m.height}, ${m.fps?.toFixed(2).replace(/\.?0+$/, "")} к/с${m.vfr ? ", переменная частота" : ""}`],
          ["Звук", m.audio ? "есть" : "нет"], ["Язык речи", langSel], ["Статус", (m.status || "active") === "archived" ? "В архиве" : "Активно"]]),
        h("div", { class: "dim trunc", style: { fontSize: "11.5px" }, title: m.path }, m.path)),
      !m.exists && h("div", { class: "card" },
        h("h3", {}, icon("link", 16), "Перепривязать перемещённый файл"),
        relinkInput,
        h("button", { class: "btn btn-sm btn-primary", onClick: async () => {
          try { await post(`/api/media/${id}/relink`, { new_path: relinkInput.value }); toast("Файл перепривязан без пересчёта!"); dropCache(id); drawn = ""; await refreshMedia(); } catch (e) { fail(e); }
        } }, "Сверить по хешу и привязать")),
      stale.length ? h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, `Модель менялась — устарели стадии: ${stale.map((s) => STAGE_RU[s] || s).join(", ")}.`)) : null,
      d.warnings.length ? h("div", { class: "stack" }, d.warnings.map((w) => h("div", { class: "msg warn" }, icon("warn", 16), h("span", {}, w)))) : null,
      h("div", { class: "card" },
        h("h3", {}, icon("flag", 15), "Теги и заметка"),
        h("div", { class: "tag-list" },
          ...(m.tags || []).map((t) => h("span", { class: "tag-pill" }, t.name,
            h("button", { title: "Убрать тег", onClick: async () => { try { await del(`/api/media/${id}/tags?name=${encodeURIComponent(t.name)}`); dropCache(id); drawn = ""; await refreshMedia(); } catch (e) { fail(e); } } }, "×"))),
          tagInput),
        noteArea,
        h("div", { class: "row" },
          h("button", { class: "btn btn-sm", onClick: async () => { try { await patch(`/api/media/${id}`, { notes: noteArea.value }); toast("Заметка сохранена"); } catch (e) { fail(e); } } }, "Сохранить заметку"),
          h("button", { class: "btn btn-sm btn-ghost", onClick: async () => {
            const next = (m.status || "active") === "archived" ? "active" : "archived";
            try { await patch(`/api/media/${id}`, { status: next }); toast(next === "archived" ? "Перенесено в архив" : "Возвращено из архива"); drawn = ""; await refreshMedia(); } catch (e) { fail(e); }
          } }, (m.status || "active") === "archived" ? "Вернуть из архива" : "В архив"))),
      ...blocks,
      h("div", { class: "card" }, h("div", { class: "row" }, h("h3", { class: "grow" }, icon("clock", 16), "Анализ"),
        job && h("span", { class: "chip" + (job.status === "done" ? " on" : job.status === "done_with_errors" ? " warn" : "") }, { queued: "в очереди", running: "идёт", done: "готов", done_with_errors: "готов с ошибками", interrupted: "прерван", cancelled: "отменён" }[job.status] || job.status)),
        job ? h("div", { class: "stages" }, stages) : h("p", { class: "muted", style: { margin: 0 } }, "Анализ не запускался."),
        h("details", {}, h("summary", { class: "dim", style: { cursor: "pointer", fontSize: "12px" } }, "Выборочный пересчёт стадий"),
          h("div", { class: "stage-checks", style: { marginTop: "8px" } }, stageChecks),
          h("div", { class: "row", style: { marginTop: "8px" } },
            h("button", { class: "btn btn-sm", onClick: async () => {
              if (!selectedStages.size) { toast("Отметьте хотя бы одну стадию", "err"); return; }
              try { await post(`/api/media/${id}/reanalyze`, { only_stages: [...selectedStages], force: true }); toast("Запущен выборочный пересчёт"); dropCache(id); drawn = ""; await refreshMedia(); } catch (e) { fail(e); }
            } }, "Пересчитать выбранные"),
            h("button", { class: "btn btn-sm btn-ghost", onClick: async () => {
              try { const r = await post(`/api/media/${id}/reanalyze`, { missing_only: true }); toast(r.job_id ? "Досчёт недостающих стадий запущен" : (r.message || "Всё актуально")); dropCache(id); drawn = ""; await refreshMedia(); } catch (e) { fail(e); }
            } }, "Досчитать устаревшие")))),
      h("div", { class: "card" }, h("div", { class: "row" },
        h("span", { class: "grow dim", style: { fontSize: "12.5px" } }, "Размер производных файлов: ", diskSpan),
        h("button", { class: "btn btn-sm", onClick: async () => { try { const r = await get(`/api/media/${id}/disk-usage`); diskSpan.textContent = fmtBytes(r.total_bytes); } catch (e) { fail(e); } } }, "Посчитать"))),
      h("div", { class: "row", style: { flexWrap: "wrap" } },
        h("button", { class: "btn", onClick: async () => { try { await post(`/api/media/${id}/reanalyze`, {}); dropCache(id); lastSig = ""; drawn = ""; await refreshMedia(); toast("Анализ запущен заново"); } catch (e) { fail(e); } } }, icon("refresh", 15), "Пересчитать"),
        h("button", { class: "btn", onClick: async () => { try { const r = await post("/api/system/clear-cache", { media_id: id }); toast(`Очищено ${fmtBytes(r.freed)}`); } catch (e) { fail(e); } } }, "Очистить кеш кадров"),
        h("button", { class: "btn btn-danger", onClick: async () => {
          if (!(await confirmBox(`Убрать «${m.name}» из библиотеки?`, "Разметка и производные файлы будут удалены. Сам видеофайл не тронут: его можно добавить снова.", "Убрать"))) return;
          try { const r = await del(`/api/media/${id}`); S.sel = null; dropCache(id); await refreshMedia(); emit("sel"); toast(`Убрано, освобождено ${fmtBytes(r.freed)}`); } catch (e) { fail(e); } } }, icon("trash", 15), "Убрать из библиотеки")));
  }
  on("sel", render); on("media", render); render();
}
