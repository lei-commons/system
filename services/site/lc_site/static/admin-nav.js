// The admin area's own navigation (owner, 2026-12-27: too many admin tabs at the top). The header has one "Admin"
// tab; inside /admin/ every section is listed in a sidebar, grouped by what it does, which becomes a menu on
// phones. Each section keeps its own address (/admin/#/approvals, /admin/#/reports/..., /admin/#/log/DAY, ...), so
// bookmarks and links in emails and the check-in still land on it. Only the way there changed: the gating, IAP's
// re-authentication and the second factor are exactly as they were (the server checks every request).
//
// Counts: approvals waiting for the owner and unread reports, read from the sections' own APIs (at most once a
// minute, and at once after an action that changes them: a view dispatches "lc-counts"). Shown on the section and,
// in total, on the Admin tab. Outside /admin/ the Admin tab shows no count: the admin APIs answer only there.
import { ADMIN_API, api, h } from "./lib.js";

export const SECTIONS = [
  { group: "Review", items: [
    { route: "approvals", label: "Approvals", count: "approvals", what: "pull requests waiting for you" },
    { route: "reports", label: "Reports", count: "reports", what: "unread reports" },
    { route: "trials", label: "Trials" },
    { route: "issues", label: "Issues" },
  ] },
  { group: "Operate", items: [
    { route: "system", label: "System", hint: "Cycle, jobs, actions, budget" },
    { route: "sources", label: "Data sources" },
  ] },
  { group: "Audit", items: [{ route: "log", label: "Log" }] },
  { group: "Security", items: [{ route: "security", label: "Second factor" }] },
];

const COUNTS = {
  approvals: async () => (await api(`${ADMIN_API}/approvals`)).pullRequests.filter((p) => !p.approved).length,
  reports: async () => (await api(`${ADMIN_API}/reports`)).unread || 0,
};
const REFRESH_MS = 60000;
const counts = {};
let fetchedAt = 0;
let fetching = null;

function paint() {
  const total = Object.values(counts).reduce((a, n) => a + (n || 0), 0);
  for (const el of document.querySelectorAll("[data-count]")) {
    const n = el.dataset.count === "total" ? total : counts[el.dataset.count] || 0;
    el.textContent = n ? String(n) : "";
    el.hidden = !n;
  }
  for (const option of document.querySelectorAll("option[data-label]")) {
    const n = counts[option.dataset.countKey] || 0;
    option.textContent = n ? `${option.dataset.label} (${n})` : option.dataset.label;
  }
  const tab = document.querySelector('#nav a[data-route="admin"]');
  if (tab) tab.setAttribute("aria-label", total ? `Admin, ${total} waiting for you` : "Admin");
}

export function refreshCounts(force = false) {
  if (!force && (fetching || Date.now() - fetchedAt < REFRESH_MS)) {
    paint();
    return fetching || Promise.resolve();
  }
  fetchedAt = Date.now();
  fetching = Promise.allSettled(Object.entries(COUNTS).map(async ([key, read]) => {
    try { counts[key] = await read(); } catch (_) { /* that section can't say now: no count shown */ }
  })).then(() => { fetching = null; paint(); });
  return fetching;
}

function badge(key, what) {
  return h("span", { class: "count-badge", "data-count": key, hidden: true, title: what || "" });
}

// The page's frame in the admin area: the sections beside the page (`root`, which the view draws into).
export function adminShell(active, root) {
  const side = h("nav", { class: "admin-side", "aria-label": "Admin sections" },
    ...SECTIONS.map((g) => h("div", { class: "admin-group" },
      h("div", { class: "admin-group-name", id: `admin-group-${g.group.toLowerCase()}` }, g.group),
      h("ul", { "aria-labelledby": `admin-group-${g.group.toLowerCase()}` }, ...g.items.map((s) => h("li", {},
        h("a", { href: `#/${s.route}`, class: s.route === active ? "active" : null,
          "aria-current": s.route === active ? "page" : null, title: s.hint || null },
        h("span", {}, s.label), s.count ? badge(s.count, s.what) : null)))))));
  const menu = h("select", { class: "admin-menu", "aria-label": "Admin section",
    onchange: (event) => { location.hash = `#/${event.target.value}`; } },
  ...SECTIONS.map((g) => h("optgroup", { label: g.group }, ...g.items.map((s) => h("option", {
    value: s.route, selected: s.route === active, "data-label": s.label, "data-count-key": s.count || null }, s.label)))));
  const shell = h("div", { class: "admin-shell" }, side,
    h("div", { class: "admin-main" }, h("div", { class: "admin-menu-row" }, menu), root));
  queueMicrotask(() => refreshCounts());
  return shell;
}

window.addEventListener("lc-counts", () => refreshCounts(true));
