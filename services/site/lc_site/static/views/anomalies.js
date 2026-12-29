// A source's anomalies (owner, 2026-12-26: "ALL anomalies MUST BE clearly traced with reasons for fixer and me (as
// admin) to analyze"): the summary of its private anomaly ledger (lc_ingest.anomaly_ledger), on the Trials tab and
// on Data sources for production sources. Records found anomalous are never published; withheld fields are left
// blank with their reason. A source in measure mode (config/sources.yaml volume_guard.measured_sources) changes
// nothing in production: these are what would have been done. Up to 10 example lines per kind; the full ledger stays in
// the bucket (anomalies/latest.jsonl).
import { fmt, h } from "../lib.js";

const share = (v) => (v === undefined || v === null ? "?%" : v > 0 && v < 0.001 ? "<0.001%" : `${+v.toFixed(3)}%`);

function exampleLine(e) {
  return h("li", {}, h("code", {}, e.directoryId || "?"), ` · no. ${e.registrationNumber || "–"} · ${e.field}: ${e.rule}`,
    e.value !== undefined ? h("span", { class: "muted" }, ` · “${e.value}”`) : null);
}

// window: {days, today} on the Trials tab, to show each kind's fix-window day.
export function anomalyBox(a, window) {
  if (!a) return h("p", { class: "muted" }, "No anomaly ledger yet: it is written by the next run.");
  if (a.error) return h("p", { class: "muted" }, `The anomaly ledger can't be read right now (${a.error}).`);
  const measured = a.mode === "measure";
  const kinds = Object.entries(a.kinds || {}).sort((x, y) => y[1].count - x[1].count);
  const withheld = Object.entries(a.withheldFields || {});
  const dayOf = (first) => (window && first ? Math.floor((Date.parse(window.today) - Date.parse(first)) / 86400000) + 1 : null);
  return h("div", { class: "anomalies" },
    h("h3", {}, "Anomalies", measured ? h("span", { class: "pill warn", style: { marginLeft: "8px" } }, "measured, not applied") : null),
    h("p", { class: "muted" }, `${a.at}: ${fmt(a.anomalousRecords)} of ${fmt(a.records)} records anomalous (${share(a.anomalousPct)})`
      + (measured ? ", which production would have left out; nothing was changed." : ", not published.")
      + (a.linesDropped ? ` The ledger keeps ${fmt(a.lines)} lines; ${fmt(a.linesDropped)} more were only counted.` : "")),
    withheld.length ? h("p", {}, h("strong", {}, measured ? "Fields that would be withheld: " : "Withheld fields: "),
      withheld.map(([f, n]) => `${f} ${fmt(n)}`).join(", ")) : null,
    kinds.length ? h("div", {}, ...kinds.map(([kind, k]) => {
      const day = dayOf(k.firstSeen);
      return h("details", { class: "history" },
        h("summary", {}, `${kind}: ${fmt(k.count)} · ${Object.entries(k.actions || {}).map(([x, n]) => `${x} ${fmt(n)}`).join(", ")}`
          + ` · since ${k.firstSeen}` + (day && window ? ` · fix day ${day} of ${window.days}` : "")),
        h("p", { class: "muted" }, k.reason),
        h("ul", { class: "feed compact" }, ...(k.examples || []).map(exampleLine)));
    })) : h("p", { class: "muted" }, "No anomalies."));
}
