// Issues (admin area; owner, 2026-12-25: errors tracked, fixed and brought "out to admin for any manual
// intervention"). The issue register the daily check-in keeps (lc_core.issues, docs/issues.md): every problem that
// stayed failing after the day's tries, its class (yours, ours to fix, or the source's outage, held automatically),
// how long it has lasted and the next step; then what was closed lately, and the sources held. Read-only.
import { ADMIN_API, api, errorBox, fmt, h } from "../lib.js";

const CLASS = {
  owner: ["bad", "Needs you"],
  ours: ["warn", "Ours to fix"],
  outside: ["idle", "Source down"],
};

function pill(cls) {
  const [tint, word] = CLASS[cls] || ["idle", cls || "?"];
  return h("span", { class: `pill ${tint}` }, word);
}

function detail(d) {
  const parts = Object.entries(d || {}).map(([k, v]) => `${k} ${typeof v === "number" ? fmt(v) : v}`);
  return parts.length ? parts.join(" · ") : "";
}

function row(i) {
  const days = i.daysSeen === 1 ? "1 day" : `${fmt(i.daysSeen)} days`;
  return h("tr", {},
    h("td", {}, pill(i.class)),
    h("td", {}, h("div", {}, i.label || i.subject), h("div", { class: "muted mono" }, i.key)),
    h("td", {}, i.action || "", i.held ? h("div", { class: "muted" }, `Held since ${i.held}: one try a day.`) : null,
      detail(i.detail) ? h("div", { class: "muted" }, detail(i.detail)) : null),
    h("td", { class: "num" }, days, h("div", { class: "muted" }, `since ${i.firstSeen}`)));
}

function closedRow(i) {
  return h("tr", {},
    h("td", {}, pill(i.class)),
    h("td", {}, h("div", {}, i.label || i.subject), h("div", { class: "muted mono" }, i.key)),
    h("td", {}, i.closedWhy || "closed"),
    h("td", { class: "num" }, i.closed || "", h("div", { class: "muted" }, `open ${fmt(i.daysSeen)} day(s)`)));
}

function table(rows, head) {
  return h("div", { class: "table-scroll" }, h("table", { class: "data" },
    h("tr", {}, ...head.map((x) => h("th", {}, x))), ...rows));
}

export async function render(root) {
  let d;
  try {
    d = await api(`${ADMIN_API}/issues`);
  } catch (error) {
    root.replaceChildren(h("div", { class: "wrap" }, errorBox(error)));
    return;
  }
  const c = d.counts || {};
  const held = Object.entries(d.holds || {});
  root.replaceChildren(h("div", { class: "wrap" },
    h("div", { class: "toolbar" }, h("h1", { style: { margin: 0, fontSize: "28px", letterSpacing: "-.02em" } }, "Issues"),
      h("span", { class: "muted" }, "What failed and stayed failed, until it works again")),
    h("p", { class: "muted" }, "The daily check-in keeps this list. Only problems still failing after all of a day's tries become issues; "
      + "a source that is down is held automatically (one try a day) and comes back by itself. Issues that need you are also emailed the day they open."),
    d.error ? h("p", { class: "held" }, `The register can't be read right now (${d.error}).`) : null,
    h("p", {}, d.day ? `As of the check-in of ${d.day}: ${fmt(c.open || 0)} open` + (c.open
      ? ` (${["owner", "ours", "outside"].filter((k) => c[k]).map((k) => `${fmt(c[k])} ${CLASS[k][1].toLowerCase()}`).join(", ")}).`
      : ".") : "The check-in hasn't written the register yet."),
    (d.open || []).length ? table(d.open.map(row), ["", "What", "Next step", "For"]) : h("p", { class: "empty" }, "No open issues."),
    held.length ? h("div", {}, h("h3", {}, "Sources held automatically"),
      h("ul", { class: "feed compact" }, ...held.map(([s, x]) => h("li", {}, h("strong", {}, s), ` since ${x.since}: ${x.why || ""}`)))) : null,
    (d.closed || []).length ? h("div", {}, h("h3", {}, "Closed lately"),
      table(d.closed.map(closedRow), ["", "What", "Why closed", "Closed"])) : null));
}
