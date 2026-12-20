// Правая панель: вкладки «Плеер», «Монтаж», «О видео».

import { S, on, emit, saveUi } from "./state.js";
import { h, clear, icon } from "./util.js";
import { mountPlayerTab } from "./player.js";
import { mountPlanTab } from "./plan.js";
import { mountAboutTab } from "./about.js";

const TABS = [["player", "Плеер"], ["plan", "Монтаж"], ["about", "О видео"]];

export function mountInspector(root) {
  const bar = h("div", { class: "tabs", role: "tablist" });
  const panes = Object.fromEntries(TABS.map(([k]) => [k, h("div", { class: "insp-scroll", role: "tabpanel", hidden: true })]));
  clear(root, bar, ...Object.values(panes));
  mountPlayerTab(panes.player); mountPlanTab(panes.plan); mountAboutTab(panes.about);

  function render() {
    clear(bar, ...TABS.map(([k, label]) => h("button", { class: "tab" + (S.insp === k ? " on" : ""), role: "tab", "aria-selected": String(S.insp === k),
      onClick: () => { S.insp = k; saveUi(); emit("insp"); } }, label,
      k === "plan" && S.plan?.plan.clips.length ? h("span", { class: "chip on", style: { height: "18px", padding: "0 6px", marginLeft: "6px", fontSize: "11px" } }, S.plan.plan.clips.length) : null)),
      h("div", { class: "grow" }),
      h("button", { class: "btn btn-icon btn-ghost", title: "Скрыть панель", "aria-label": "Скрыть панель", onClick: () => { S.inspOff = true; saveUi(); emit("layout"); } }, icon("panel-r", 17)));
    for (const [k, el] of Object.entries(panes)) el.hidden = S.insp !== k;
  }
  on("insp", render); on("plan", render); on("plan-local", render); on("layout", render);
  render();
}
