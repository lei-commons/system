// The admin area's Reports page (owner, 2026-12-27; lc_site.reports): reports such as the anomaly impact replay,
// read here instead of outside the system. #/reports lists them, newest first, read or unread; #/reports/KIND?id=DAY
// shows one in full. "Mark as read" needs no authenticator code (the owner's decision; it is still recorded in the
// decision log), and starts the clock: the site removes a report read more than config/site.yaml
// reports.remove_after_read_days ago. Everything is drawn with h(), so no report text is ever parsed as HTML.
import { ADMIN_API, api, errorBox, fmt, h } from "../lib.js";

const share = (v) => (v === undefined || v === null ? "?%" : v > 0 && v < 0.001 ? "<0.001%" : `${+v.toFixed(3)}%`);
const day = (ts) => (ts ? String(ts).slice(0, 10) : "");
const counts = (o) => Object.entries(o || {}).map(([k, n]) => `${k} ${fmt(n)}`).join(", ");

async function markRead(kind, id) {
  const response = await fetch(`${ADMIN_API}/reports/read`, {
    method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ kind, id }),
  });
  let data = {};
  try { data = await response.json(); } catch (_) { /* answered without JSON */ }
  return { ok: response.ok && data.ok !== false, message: data.message || `${response.status}` };
}

function readState(r) {
  return r.read
    ? h("span", { class: "pill idle", title: `Read on ${day(r.read.readAt)}` }, `✓ Read · removed on ${day(r.removeOn)}`)
    : h("span", { class: "pill warn" }, "● Unread");
}

function readButton(r, onDone) {
  if (r.read) return null;
  const status = h("span", { class: "action-status", role: "status" });
  const button = h("button", {
    type: "button", class: "btn primary",
    title: "No authenticator code needed. Recorded in the decision log.",
    onclick: async () => {
      button.disabled = true;
      status.className = "action-status";
      status.textContent = "Marking…";
      let result;
      try {
        result = await markRead(r.kind, r.id);
      } catch (error) {
        result = { ok: false, message: `Couldn't reach the site (${error.message}).` };
      }
      status.className = `action-status ${result.ok ? "good" : "bad"}`;
      status.textContent = `${result.ok ? "✓" : "✕"} ${result.message}`;
      if (result.ok) {
        window.dispatchEvent(new Event("lc-counts")); // the Admin tab's unread count
        setTimeout(onDone, 1200);
      }
      else button.disabled = false;
    },
  }, "Mark as read");
  return h("span", { class: "toolbar", style: { margin: 0 } }, button, status);
}

// ---- the list ----

function headline(r) {
  const x = r.headline || {};
  if (r.kind !== "anomaly-impact") return "";
  return `${fmt(x.sources)} sources · ${fmt(x.records)} records · ${fmt(x.anomalousRecords)} anomalous (${share(x.anomalousPct)})`
    + ` · ${fmt(x.publishedWithFieldsChanged)} published with a field changed`
    + (x.wouldHold ? ` · ${fmt(x.wouldHold)} over the limit` : "");
}

function listRow(r, reload) {
  const href = `#/reports/${encodeURIComponent(r.kind)}?id=${encodeURIComponent(r.id)}`;
  return h("section", { class: `card card-pad source-row ${r.read ? "approved" : "pending"}` },
    h("div", { class: "source-row-head" },
      h("div", {},
        h("div", { class: "source-name" }, h("a", { href }, `${r.kindTitle}, ${r.at}`)),
        h("div", { class: "muted" }, headline(r))),
      readState(r)),
    h("div", { class: "toolbar", style: { margin: "8px 0 0" } }, h("a", { class: "btn", href }, "Open"), readButton(r, reload)));
}

async function renderList(root, isActive) {
  const d = await api(`${ADMIN_API}/reports`);
  if (!isActive()) return;
  const reload = () => isActive() && renderList(root, isActive).catch((e) => root.replaceChildren(h("div", { class: "wrap" }, errorBox(e))));
  root.replaceChildren(h("div", { class: "wrap" },
    h("div", { class: "toolbar" }, h("h1", { style: { margin: 0, fontSize: "28px", letterSpacing: "-.02em" } }, "Reports"),
      h("span", { class: "muted" }, d.unread ? `${fmt(d.unread)} unread` : "Nothing unread")),
    h("p", { class: "muted" }, "Reports the system writes for you, newest first. Marking one read needs no code; "
      + `the site then removes it ${fmt(d.removeAfterReadDays)} days later. Unread reports stay until their bucket's own retention ends.`),
    ...(d.kinds || []).map((k) => h("p", { class: "muted" }, h("strong", {}, k.title), `: ${k.description}`)),
    ...(d.errors || []).map((e) => h("p", { class: "held" }, `${e.kind} can't be read right now (${e.error}).`)),
    (d.reports || []).length ? (d.reports || []).map((r) => listRow(r, reload)) : h("p", { class: "empty" }, "No reports.")));
}

// ---- one anomaly impact report ----

function kpi(value, label) {
  return h("div", { class: "kpi" }, h("div", {}, h("div", { class: "kpi-value num" }, value), h("div", { class: "kpi-label" }, label)));
}

function table(head, rows) {
  return h("div", { class: "table-scroll" }, h("table", { class: "data" },
    h("tr", {}, ...head.map((x) => h("th", {}, x))), ...rows));
}

function exampleLine(e) {
  return h("li", {}, h("code", {}, e.directoryId || "?"), ` · no. ${e.registrationNumber || "–"} · ${e.field || "?"}`
    + ` · ${e.action || ""}: ${e.rule || ""}`, e.value !== undefined ? h("span", { class: "muted" }, ` · “${e.value}”`) : null);
}

function sourceRow(s) {
  const kinds = s.kinds || [];
  return h("details", { class: "history card card-pad", style: { marginTop: "8px" } },
    h("summary", {}, h("strong", {}, s.label), ` (${s.source}) · ${fmt(s.records)} records · ${fmt(s.anomalousRecords)} anomalous`
      + ` (${share(s.anomalousPct)}) · ${fmt(s.publishedWithFieldsChanged)} with a field changed`,
      s.wouldHold ? h("span", { class: "pill bad", style: { marginLeft: "8px" } }, "over the limit: would be held") : null,
      s.stored ? null : h("span", { class: "pill idle", style: { marginLeft: "8px" } }, "no store")),
    s.tombstones ? h("p", { class: "muted" }, `${fmt(s.tombstones)} tombstones, counted apart.`) : null,
    Object.keys(s.fields || {}).length ? h("p", {}, h("strong", {}, "Fields changed: "),
      Object.entries(s.fields).map(([f, a]) => `${f} (${counts(a)})`).join("; ")) : null,
    Object.keys(s.passed || {}).length ? h("p", { class: "muted" }, `Passed on purpose: ${counts(s.passed)}`) : null,
    kinds.length ? h("div", {}, ...kinds.map((k) => h("details", { class: "history" },
      h("summary", {}, `${k.kind}: ${fmt(k.count)} · ${counts(k.actions)}`),
      h("p", { class: "muted" }, k.reason),
      (k.examples || []).length ? h("ul", { class: "feed compact" }, ...k.examples.map(exampleLine))
        : h("p", { class: "muted" }, "No examples kept."))),
    h("p", { class: "muted", style: { fontSize: "12px" } }, s.examplesFrom === "summary"
      ? "Examples from the summary (up to 3 per kind): the source's own report couldn't be read."
      : "Up to 10 examples per kind, from the source's own report."))
      : h("p", { class: "muted" }, "No anomalies."));
}

function anomalyImpact(d) {
  const t = d.total || {};
  const held = t.wouldHold || [];
  return [
    h("p", { class: "muted" }, `Run on ${d.at}${d.modeNow ? `, while production was in ${d.modeNow} mode` : ""}. `
      + `Rules: ${d.rules || "?"}. Limit: ${d.maxAnomalousPct ?? "?"}% anomalous records per source.`),
    h("div", { class: "kpis" },
      kpi(fmt(t.records), `records screened in ${fmt(t.sources)} sources`),
      kpi(fmt(t.anomalousRecords), `anomalous, not published (${share(t.anomalousPct)})`),
      kpi(fmt(t.publishedWithFieldsChanged), "published with a field withheld or repaired"),
      kpi(fmt(held.length), "sources over the limit")),
    held.length ? h("p", { class: "held" }, `Would be held: ${held.join(", ")}.`) : null,
    h("h3", {}, "Kinds"),
    (d.kinds || []).length ? table(["Kind", "Action", "Count", "Top sources"], d.kinds.map((k) => h("tr", {},
      h("td", {}, h("div", {}, k.kind), h("div", { class: "muted" }, k.reason)),
      h("td", {}, counts(k.actions)),
      h("td", { class: "num" }, fmt(k.count), h("div", { class: "muted" }, `${fmt(k.sources)} source(s)`)),
      h("td", {}, (k.topSources || []).map((s) => `${s.label} ${fmt(s.count)}`).join(", ")))))
      : h("p", { class: "muted" }, "No anomalies."),
    Object.keys(d.withheldFields || {}).length ? h("p", {}, h("strong", {}, "Withheld fields: "), counts(d.withheldFields)) : null,
    Object.keys(d.passed || {}).length ? h("p", { class: "muted" }, `Passed on purpose: ${counts(d.passed)}`) : null,
    h("h3", {}, "Sources"),
    ...(d.sources || []).map(sourceRow),
    (d.skipped || []).length ? h("div", {}, h("h3", {}, "Skipped"),
      h("ul", { class: "feed compact" }, ...d.skipped.map((s) => h("li", {}, h("strong", {}, s.source), ` ${s.why}`)))) : null,
  ];
}

const DETAIL = { "anomaly-impact": anomalyImpact };

async function renderReport(root, kind, id, isActive) {
  const d = await api(`${ADMIN_API}/reports/${encodeURIComponent(kind)}/${encodeURIComponent(id)}`);
  if (!isActive()) return;
  const again = () => isActive() && renderReport(root, kind, id, isActive).catch((e) => root.replaceChildren(h("div", { class: "wrap" }, errorBox(e))));
  const body = DETAIL[kind] ? DETAIL[kind](d) : [h("p", { class: "muted" }, "This page can't show this kind of report yet.")];
  root.replaceChildren(h("div", { class: "wrap" },
    h("p", {}, h("a", { href: "#/reports" }, "← All reports")),
    h("div", { class: "toolbar" }, h("h1", { style: { margin: 0, fontSize: "28px", letterSpacing: "-.02em" } }, `${d.kindTitle}, ${d.id}`),
      readState(d), readButton(d, again)),
    d.description ? h("p", { class: "muted" }, d.description) : null,
    ...body));
}

export async function render(root, arg, params) {
  let active = true;
  const isActive = () => active;
  const id = params && params.get("id");
  if (arg && id) await renderReport(root, arg, id, isActive);
  else await renderList(root, isActive);
  return () => { active = false; };
}
