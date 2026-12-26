// Data sources: every source in the registry, its terms and Claude's reading of
// them, and the owner's decision. Approve, deny or keep pending at any time; each
// opens a small form right here, asking for a reason and a fresh authenticator code.
// Only approved sources are fetched, and only their records reach the snapshot,
// database and this site.
//
// The owner can also add a source, edit any of its attributes, remove one that isn't
// built, and leave Claude a suggestion (hints, URLs; up to 1,000 characters). Those
// edits are laid over the registry in git; a source's id, its approval and its
// pipeline (job, store, record id) are shown but can't be changed here.
import { ADMIN_API, actionBar, api, codeForm, errorBox, flag, fmt, h } from "../lib.js";
import { anomalyBox } from "./anomalies.js";

const STATUS = { approved: ["good", "✓", "Approved"], denied: ["bad", "✕", "Denied"], pending: ["warn", "◷", "Pending"],
  invalid: ["bad", "⊘", "Invalid"], unknown: ["idle", "?", "Unknown"] };
const RISK = { low: "good", medium: "warn", high: "bad", unknown: "idle" };
const FILTERS = [["all", "All"], ["approved", "Approved"], ["pending", "Pending"], ["denied", "Denied"], ["invalid", "Invalid"], ["built", "In use"],
  ["unbuilt", "Not built yet"], ["yours", "Added or edited by you"]];

const when = (t) => (t ? (String(t).length <= 10 ? t : new Date(t).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short" })) : "–");
const who = (by) => (by || "").replace(/^owner:/, "") || "you";

function statusPill(status) {
  const [kind, icon, word] = STATUS[status] || STATUS.unknown;
  return h("span", { class: `pill ${kind}` }, icon, " ", word);
}

function tile(value, label, kind) {
  return h("div", { class: `kpi${kind ? " " + kind : ""}` }, h("div", {}, h("div", { class: "kpi-value num" }, fmt(value)),
    h("div", { class: "kpi-label" }, label)));
}

function host(url) {
  try { return new URL(url).host; } catch (_) { return url; }
}

function link(href, text) {
  return href && /^https?:\/\//.test(href) ? h("a", { href, target: "_blank", rel: "noopener noreferrer" }, text, " ↗")
    : h("span", { class: "muted" }, "–");
}

const SHORT = { "source-approve": "Approve", "source-deny": "Deny", "source-pending": "Keep pending",
  "source-retry": "Re-approve for a new trial" };

// A source on trial is marked invalid after failing on several separate days (lc_core.validity); its job stops
// until it is re-approved, and then gets as many days again.
const sentence = (text) => (text ? (/[.!?]$/.test(text) ? text : text + ".") : "");
const isInvalid = (s) => (s.validity || {}).state === "invalid";

function validityBox(s) {
  const v = s.validity;
  if (!v) return null;
  const earlier = v.history && v.history.length ? h("details", { class: "history" }, h("summary", {}, `Earlier invalid marks (${v.history.length})`),
    h("ul", {}, ...v.history.map((x) => h("li", {}, `Invalid on ${when(x.at)}: ${x.reason || "no reason recorded"}`
      + (x.reapprovedAt ? ` · re-approved by ${who(x.reapprovedBy)} on ${when(x.reapprovedAt)}` : ""))))) : null;
  if (v.state === "invalid") {
    return h("div", {}, h("p", { class: "held" }, h("strong", {}, `Invalid since ${when(v.at)}. `), sentence(v.reason),
      " Its trial no longer runs. Re-approve it to try again for ", String(v.threshold), " days."), earlier);
  }
  if (v.state === "retrying") {
    return h("div", {}, h("p", { class: "muted" }, `Re-approved on ${when(v.at)}: its trial runs again from the next cycle.`), earlier);
  }
  const since = v.retrialSince ? `Re-approved on ${when(v.retrialSince)}. ` : "";
  if (v.state === "failing") {
    // Only days that aren't our own faults count (owner, 2026-12-25); a fix's trial_restart drops the days so far.
    const ours = v.notCounted || [];
    const oursText = ours.length ? ` ${ours.length} more day(s) failed through our own faults and don't count (${ours.map((d) => d.day).join(", ")}).` : "";
    const restarted = v.restart ? ` Count restarted ${when(v.restart.at)} (${v.restart.marker}: ${v.restart.why}).` : "";
    return h("div", {}, h("p", { class: "held" }, `${since}Trial failing on ${v.failedDays.length} of ${v.threshold} counted days`
      + (v.failedDays.length ? ` (${v.failedDays.join(", ")})` : "") + `: it is marked invalid on day ${v.threshold}.${oursText}${restarted} `
      + `Last: ${v.reason || "?"}`), earlier);
  }
  return since || earlier ? h("div", {}, since ? h("p", { class: "muted" }, since + "No failures since.") : null, earlier) : null;
}

// ---- the edit form (also used, empty, to add a source) ----

const TEXT = [["name", "Name", "text"], ["country", "Country (two letters, * for global)", "text"], ["url", "Data URL", "url"],
  ["terms_url", "Licence or terms URL", "url"], ["licence", "Licence", "text"]];
const PICK = [["access", "Access"], ["method", "Method"], ["cadence", "Updates"]];
const ASSESS = [["commercial", "Commercial use"], ["attribution", "Attribution"]];

function input(name, value, type, max) {
  return h("input", { name, type, value: value ?? "", maxlength: max, spellcheck: type === "text" ? "true" : "false" });
}

function select(name, value, choices) {
  return h("select", { name }, h("option", { value: "" }, "–"),
    ...choices.map((c) => h("option", { value: c, selected: c === value }, c)));
}

function counted(textarea, max) {
  const counter = h("div", { class: "counter muted" });
  const update = () => {
    counter.textContent = `${textarea.value.length} / ${fmt(max)}`;
    counter.classList.toggle("over", textarea.value.length > max);
  };
  textarea.addEventListener("input", update);
  update();
  return counter;
}

function sourceFields(s, d) {
  const a = s.assessment || {};
  const lim = d.limits || {};
  const ch = d.choices || {};
  const els = {};
  const grid = h("div", { class: "edit-grid" });
  for (const [k, label, type] of TEXT) {
    els[k] = input(k, s[k], type, k === "name" ? lim.name : k === "country" ? 2 : lim.text);
    grid.append(h("label", {}, label, els[k]));
  }
  for (const [k, label] of PICK) {
    els[k] = select(k, s[k], ch[k] || []);
    grid.append(h("label", {}, label, els[k]));
  }
  els.risk = select("risk", a.risk, ch.risk || []);
  grid.append(h("label", {}, "Risk", els.risk));
  for (const [k, label] of ASSESS) {
    els[k] = input(k, a[k], "text", 200);
    grid.append(h("label", {}, label, els[k]));
  }
  els.summary = h("textarea", { name: "summary", maxlength: lim.summary, rows: 4 }, a.summary || "");
  grid.append(h("div", { class: "edit-wide" }, h("label", {}, "Assessment of the terms", els.summary), counted(els.summary, lim.summary)));
  els.verified = h("input", { type: "checkbox", name: "verified", checked: !!a.verified });
  grid.append(h("label", { class: "check edit-wide" }, els.verified, "I've checked these terms myself (it then stops counting as needing review)"));
  return { grid, els };
}

// The fields that differ from `s` (all filled ones, for a new source); assessment fields go under `assessment`.
function changes(els, s) {
  const a = s.assessment || {};
  const out = {};
  const assessment = {};
  for (const [k] of [...TEXT, ...PICK]) {
    const v = k === "country" ? els[k].value.trim().toUpperCase() : els[k].value.trim();
    if (v !== (s[k] ?? "")) out[k] = v;
  }
  for (const k of ["risk", "commercial", "attribution", "summary"]) {
    const v = els[k].value.trim();
    if (v !== (a[k] ?? "")) assessment[k] = v;
  }
  if (els.verified.checked !== !!a.verified) assessment.verified = els.verified.checked;
  if (Object.keys(assessment).length) out.assessment = assessment;
  return out;
}

function fixed(s) {
  const p = s.pipeline;
  return h("div", { class: "edit-fixed muted" }, "Not editable here: id ", h("code", {}, s.id),
    p ? [" · job ", h("code", {}, p.job), " · store ", h("code", {}, p.store), " · records as ", h("code", {}, p.records_as)] : null,
    " · approval (use its own buttons). Changing those needs a code change, so a running job can't break.");
}

function editButton(s, d, reload) {
  return { label: "Edit", help: "Change its name, URLs, licence or assessment", open: (panel) => {
    const { grid, els } = sourceFields(s, d);
    codeForm(panel, { title: `Edit ${s.name}`, help: "Only what you change is saved; the rest stays as it is.",
      fields: [grid, fixed(s)], action: `source-edit:${s.id}`, confirmLabel: "Save changes", reasonOptional: true,
      reasonHint: "Why? (optional; by default the changed fields are recorded)", onDone: reload,
      collect: () => {
        const fields = changes(els, s);
        if (!Object.keys(fields).length) return "Nothing has changed yet.";
        if ("name" in fields && !fields.name) return "A source needs a name.";
        return { fields };
      } });
  } };
}

function hintButton(s, d, reload) {
  const max = (d.limits || {}).hint || 1000;
  const current = (s.owner || {}).hint || "";
  return { label: current ? "Edit suggestion for Claude" : "Suggest to Claude", help: "Hints, URLs, anything useful for this source",
    open: (panel) => {
      const text = h("textarea", { name: "hint", maxlength: max, rows: 5, placeholder:
        "Hints for Claude about this source: where the bulk files are, an API, a contact page, terms to check, what to watch out for…" }, current);
      codeForm(panel, { title: `Suggestion for Claude: ${s.name}`, help: "Claude reads it at the start of each working session.",
        fields: [text, counted(text, max)], action: `source-hint:${s.id}`, confirmLabel: current ? "Save suggestion" : "Save suggestion",
        reasonOptional: true, onDone: reload,
        collect: () => {
          const hint = text.value.trim();
          if (hint.length > max) return `Keep it to ${fmt(max)} characters.`;
          if (hint === current.trim()) return "Nothing has changed yet.";
          return { hint };
        } });
    } };
}

// ---- a source's licence (licence pass-through §3.2 and §6.5) ----
// The admin corrects a licence URL or statement here; the edit goes into the licence overlay (licence-edits.json),
// which the site, the API, the next snapshot and DeDi read, until a pull request copies it into the registry.
// Class and permissions change what users may do, so they are shown but need a pull request.

const PERMISSION_WORDS = { commercial: "commercial use", adaptation: "adaptation", redistribution: "redistribution",
  share_alike: "share-alike", attribution: "attribution", indicate_changes: "indicate changes", no_endorsement: "no endorsement" };
const LICENCE_LONG = [["basis", "Basis (the written basis for redistributing it)"], ["attribution_text", "Attribution"],
  ["notice_text", "Notice (a statement the licence requires)"]];
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const asText = (v) => (v === null || v === undefined || v === "" ? "(none)" : typeof v === "boolean" ? (v ? "yes" : "no") : String(v));

function licenceFields(L, lim) {
  const e = L.effective;
  const els = {};
  const grid = h("div", { class: "edit-grid" });
  const text = (k, label, type = "text") => {
    els[k] = input(k, e[k], type, lim[k]);
    grid.append(h("label", {}, label, els[k]));
  };
  if (e.stated) text("name", "Licence name");
  text("version", "Version");
  text("label", e.stated ? "Label (only shown when no licence is stated)" : "Label (shown instead of a licence name)");
  text("url", e.stated ? "Licence page" : "Provider page", "url");
  text("terms_url", "Terms of use page", "url");
  for (const [k, label] of LICENCE_LONG) {
    els[k] = h("textarea", { name: k, maxlength: lim[k], rows: 3 }, e[k] || "");
    grid.append(h("div", { class: "edit-wide" }, h("label", {}, label, els[k]), counted(els[k], lim[k])));
  }
  els.click_through = h("input", { type: "checkbox", name: "click_through", checked: !!e.click_through });
  grid.append(h("label", { class: "check edit-wide" }, els.click_through,
    "Click-through required: users accept the terms page before downloading its data or reaching it through an API key"));
  els.verified_by = input("verified_by", e.verified_by, "text", lim.verified_by);
  els.verified_on = h("input", { name: "verified_on", type: "date", value: e.verified_on || "" });
  grid.append(h("label", {}, "Verified by", els.verified_by), h("label", {}, "Verified on", els.verified_on));
  return { grid, els };
}

// The fields that differ from the licence as it shows now; an emptied text clears the field (null).
function licenceChanges(els, e) {
  const out = {};
  for (const [k, el] of Object.entries(els)) {
    const v = k === "click_through" ? el.checked : (el.value.trim() || null);
    if (v !== (k === "click_through" ? !!e[k] : (e[k] ?? null))) out[k] = v;
  }
  return out;
}

function licenceFixed(L) {
  const e = L.effective;
  const p = e.permissions || {};
  return h("div", { class: "edit-fixed" },
    h("dl", { class: "mini wide" },
      h("div", {}, h("dt", {}, "Class"), h("dd", {}, h("code", {}, e.class), h("span", { class: "muted" }, "  (changes need a pull request)"))),
      h("div", {}, h("dt", {}, "Licence stated"), h("dd", {}, e.stated ? "yes" : "no", " · id ", h("code", {}, e.id))),
      h("div", { class: "edit-wide" }, h("dt", {}, "Permissions"), h("dd", {},
        ...Object.entries(PERMISSION_WORDS).map(([k, word]) => h("span", { class: `chip${p[k] ? " on" : ""}` }, `${p[k] ? "✓" : "✕"} ${word}`)),
        h("span", { class: "muted" }, "  (changes need a pull request)")))));
}

function licenceOverlayLine(L) {
  const n = (L.notCopied || []).length;
  const line = h("div", { class: n ? "held" : "muted" }, n
    ? `Overlay: ${plural(n, "edit")} not yet copied to the registry (${L.notCopied.join(", ")}); until a pull request copies `
      + `${n === 1 ? "it" : "them"} into config/sources.yaml, the overlay governs.`
    : "Overlay: no edits waiting to be copied to the registry.");
  const history = (L.history || []).length ? h("details", { class: "history" }, h("summary", {}, `View history (${L.history.length})`),
    h("ul", {}, ...L.history.map((x) => h("li", {}, `${when(x.at)} · ${who(x.by)} · ${x.field}: ${asText(x.old)} → ${asText(x.new)}`)))) : null;
  return h("div", {}, line, history);
}

function licenceButton(s, d, reload) {
  const L = s.licenceRecord;
  const lv = d.licence || {};
  if (!L || L.error || !lv.editable) return null;
  const lim = lv.limits || {};
  return { label: "Licence", help: "Correct its licence URL or statements; class and permissions need a pull request",
    open: (panel) => {
      const { grid, els } = licenceFields(L, lim);
      codeForm(panel, { title: `Data sources ▸ ${s.name} ▸ Licence`, help: "Only what you change is saved. The site and API "
        + "show it at once; the next snapshot and DeDi carry it.",
      fields: [licenceFixed(L), grid, licenceOverlayLine(L)], action: `licence-edit:${s.id}`,
      confirmLabel: "Save (needs a fresh authenticator code)", reasonOptional: true,
      reasonHint: "Why? (optional; the changed fields and their old and new values are recorded)", onDone: reload,
      collect: () => {
        const fields = licenceChanges(els, L.effective);
        if (!Object.keys(fields).length) return "Nothing has changed yet.";
        for (const k of ["url", "terms_url"]) {
          const v = k in fields ? fields[k] : L.effective[k];
          if (v && !/^https:\/\/[^\s<>"'`\\]+$/.test(v)) return `The ${k === "url" ? "licence or provider page" : "terms page"} must be an https address.`;
        }
        const click = "click_through" in fields ? fields.click_through : L.effective.click_through;
        const terms = "terms_url" in fields ? fields.terms_url : L.effective.terms_url;
        if (click && !terms) return "A click-through needs the terms page users accept.";
        for (const [k, v] of Object.entries(fields)) {
          if (typeof v === "string" && /[<>]/.test(v)) return `${k} must not hold HTML (no < or >).`;
        }
        return { fields };
      } });
    } };
}

// ---- a source's credential (owner decision 2026-12-24; lc_core.credentials) ----
// A source that declares one (an SFTP login, an API key) is given it here: stored in Secret Manager as a new version,
// never in a repository or a log, and never shown again. The page shows only whether it is set, since when, and the
// last login's result.
const FIELD_LABEL = { username: "Username", password: "Password", key: "Key" };
const SECRET_FIELDS = new Set(["password", "key"]);
const LOGIN = { ok: ["good", "Last login worked"], refused: ["bad", "Last login was refused: check the source's site and set the credential again"],
  missing: ["warn", "Waiting: the job found no credential set"] };

function credentialBox(s) {
  const c = s.credential;
  if (!c) return null;
  const login = c.lastLogin && LOGIN[c.lastLogin.result];
  return h("div", { class: "hint-box" }, h("strong", {}, `Credential (${c.kind})`),
    h("span", { class: "muted" }, c.error ? ` · its state can't be read right now (${c.error})`
      : c.set ? ` · set on ${when(c.setOn)} (version ${c.version})` : " · not set: the job waits until you set it"),
    login ? h("div", {}, h("span", { class: `pill ${login[0]}` }, login[1]), h("span", { class: "muted" }, ` · ${when(c.lastLogin.at)}`)) : null);
}

function credentialButton(s, reload) {
  const c = s.credential;
  if (!c) return null;
  return { label: c.set ? "Replace credential" : "Set credential", tone: c.set ? "" : "primary",
    help: "Stored in Secret Manager only; never shown again, never logged", open: (panel) => {
      const els = {};
      const grid = h("div", { class: "edit-grid" }, ...c.fields.map((f) => {
        els[f] = h("input", { name: `credential-${f}`, type: SECRET_FIELDS.has(f) ? "password" : "text", maxlength: 512,
          autocomplete: "off", spellcheck: "false", "aria-label": FIELD_LABEL[f] || f });
        return h("label", {}, FIELD_LABEL[f] || f, els[f]);
      }));
      codeForm(panel, { title: `Data sources ▸ ${s.name} ▸ ${c.set ? "Replace" : "Set"} credential`,
        help: "As the source publishes it. Saved as a new version in Secret Manager; the decision log records that you set it, "
          + "never the values.",
        fields: [grid], action: `credential-set:${s.id}`, confirmLabel: "Save (needs a fresh authenticator code)",
        reasonOptional: true, reasonHint: "Why? (optional; e.g. 'as published on the source's download page')",
        onDone: () => { for (const el of Object.values(els)) el.value = ""; reload(); },
        collect: () => {
          const credential = {};
          for (const f of c.fields) {
            if (!els[f].value.trim()) return `Enter the ${(FIELD_LABEL[f] || f).toLowerCase()}.`;
            credential[f] = els[f].value;
          }
          return { credential };
        } });
    } };
}

function removeButton(s, reload) {
  if (!s.removable) return null;
  return { label: "Remove", tone: "danger", help: "Take it off the list", open: (panel) => codeForm(panel, {
    title: `Remove ${s.name}`, help: "It leaves this list; its history stays in the control bucket.", action: `source-remove:${s.id}`,
    confirmLabel: "Confirm: Remove", tone: "danger", reasonOptional: true, onDone: reload }) };
}

function addPanel(d, reload) {
  const panel = h("div", { class: "action-panel", hidden: true });
  const button = h("button", { type: "button", class: "btn primary", onclick: () => {
    const blank = { assessment: { risk: "unknown" } };
    const { grid, els } = sourceFields(blank, d);
    codeForm(panel, { title: "Add a data source", help: "It starts pending: nothing is fetched until it's built and you approve it.",
      fields: [grid], action: "source-add", confirmLabel: "Add source", reasonOptional: true, onDone: reload,
      collect: () => {
        const fields = changes(els, {});
        if (!fields.name || !fields.country) return "A new source needs at least a name and a country.";
        return { fields };
      } });
  } }, "+ Add a source");
  return { button, panel };
}

// ---- a row ----

function row(s, d, reload) {
  const a = s.assessment || {};
  const ap = s.approval || {};
  const o = s.owner || {};
  const held = s.records && ap.status !== "approved";
  const extra = [credentialButton(s, reload),
    ...(s.editable ? [editButton(s, d, reload), hintButton(s, d, reload), removeButton(s, reload)] : []),
    licenceButton(s, d, reload)].filter(Boolean);
  const L = s.licenceRecord;
  const waiting = L && L.notCopied ? L.notCopied.length : 0;
  return h("section", { class: `card card-pad source-row ${ap.status || ""}${isInvalid(s) ? " invalid" : ""}`, id: `source-${s.id}` },
    h("div", { class: "source-row-head" },
      h("span", { class: "flag big" }, s.country && s.country !== "*" ? flag(s.country) : "🌐"),
      h("div", { style: { flex: 1, minWidth: 0 } },
        h("div", { class: "source-name" }, s.name, " ", h("span", { class: "muted mono", style: { fontSize: "12px" } }, s.id)),
        h("div", { class: "muted" }, [s.country === "*" ? "global" : s.country, s.access, s.method, s.cadence].filter(Boolean).join(" · "))),
      isInvalid(s) ? statusPill("invalid") : statusPill(ap.status)),
    h("div", { class: "toolbar", style: { margin: "4px 0 0" } },
      h("span", { class: `pill ${RISK[a.risk] || "idle"}` }, `risk: ${a.risk || "unknown"}`),
      s.built ? h("span", { class: "chip" }, `in use · ${s.records ? fmt(s.records) + " records" : "no records yet"}`)
        : h("span", { class: "chip" }, "not built yet"),
      h("span", { class: "chip" }, `licence: ${s.licence || "unknown"}`),
      L && L.effective ? h("span", { class: "chip" }, `class: ${L.effective.class}`) : null,
      waiting ? h("span", { class: "chip warnish" }, `licence: ${plural(waiting, "edit")} not yet copied to the registry`) : null,
      a.verified ? h("span", { class: "chip" }, "✓ terms checked by you") : h("span", { class: "chip warnish" }, "terms not yet verified by you"),
      o.added ? h("span", { class: "chip on" }, "added by you") : null),
    h("dl", { class: "mini wide" },
      h("div", {}, h("dt", {}, "Data"), h("dd", {}, link(s.url, s.url ? host(s.url) : ""))),
      h("div", {}, h("dt", {}, "Licence or terms"), h("dd", {}, link(s.terms_url, "Read the terms"))),
      h("div", {}, h("dt", {}, "Commercial use"), h("dd", {}, a.commercial || "unknown")),
      h("div", {}, h("dt", {}, "Attribution"), h("dd", {}, a.attribution || "unknown"))),
    h("p", { class: "assessment" }, h("strong", {}, "Assessment: "), a.summary || "Not assessed yet.",
      h("span", { class: "muted" }, " Not legal advice.")),
    o.hint ? h("div", { class: "hint-box" }, h("strong", {}, "Your suggestion for Claude"),
      h("span", { class: "muted" }, ` · ${when(o.hint_at)}`), h("div", { class: "hint-text" }, o.hint)) : null,
    validityBox(s),
    credentialBox(s),
    s.stage === "production" ? anomalyBox(s.anomalies) : null,
    held ? h("p", { class: "held" }, "Records are kept in the private store and ledger, but left out of the snapshot, database and site while this source isn't approved.") : null,
    h("div", { class: "decision muted" }, ap.decided ? `Last decision: ${ap.status} by ${ap.by} on ${when(ap.at)}${ap.reason ? " · “" + ap.reason + "”" : ""}`
      : `Starting status: ${ap.status}${ap.reason ? " · " + ap.reason : ""}`,
    o.edited_at ? ` · ${o.added ? "added" : "edited"} by ${who(o.edited_by)} on ${when(o.edited_at)}` : ""),
    s.history && s.history.length ? h("details", { class: "history" }, h("summary", {}, `Earlier decisions (${s.history.length})`),
      h("ul", {}, ...s.history.map((x) => h("li", {}, `${x.status} by ${x.by} on ${when(x.at)}${x.reason ? " · “" + x.reason + "”" : ""}`)))) : null,
    s.actions.length || extra.length ? h("div", { style: { marginTop: "10px" } },
      actionBar(s.actions, reload, (x) => SHORT[x.id.split(":")[0]] || x.label, extra)) : null,
    !s.removable && s.editable && s.removeBlocked && !s.built ? h("div", { class: "muted", style: { fontSize: "12px", marginTop: "4px" } },
      `Remove: ${s.removeBlocked}`) : null);
}

const CHANGE = { add: "added", edit: "edited", remove: "removed", hint: "suggestion for Claude" };

// The licence overlay, for the whole page: can't be read (editing off, the registry's values used), edits that
// don't apply, and how many edits wait to be copied to the registry by pull request.
function licenceNote(l) {
  if (!l) return null;
  return [
    l.error ? h("p", { class: "held" }, `The licence overlay can't be read right now (${l.error}), so every licence shows the registry's values, and licence editing is off until it can be read.`) : null,
    !l.error && (l.warnings || []).length ? h("div", { class: "held" }, h("strong", {}, "Licence edits not applied: "),
      "the registry's values are used for these.", h("ul", { style: { margin: "6px 0 0" } }, ...l.warnings.map((w) => h("li", {}, w)))) : null,
    l.notCopied ? h("p", { class: "muted" }, `${plural(l.notCopied, "licence edit")} not yet copied to the registry (config/sources.yaml). `
      + "Until a pull request copies them, the overlay governs what the site, the API, the snapshot and DeDi show.") : null,
  ];
}

export async function render(root, arg, params) {
  let d;
  try {
    d = await api(`${ADMIN_API}/sources`);
  } catch (error) {
    root.replaceChildren(h("div", { class: "wrap" }, errorBox(error)));
    return;
  }
  const reload = () => render(root, arg, params);
  const filter = FILTERS.some(([k]) => k === arg) ? arg : "all";
  const query = (params && params.get("q")) || "";
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  const matches = (s) => words.every((w) => [s.name, s.id, s.country, s.licence, (s.assessment || {}).risk]
    .some((v) => String(v || "").toLowerCase().includes(w)));
  const shown = d.sources.filter((s) => (filter === "all" || (filter === "built" ? s.built : filter === "unbuilt" ? !s.built
    : filter === "yours" ? !!((s.owner && (s.owner.edited_at || s.owner.hint)) || (s.licenceRecord && (s.licenceRecord.edited || []).length))
    : filter === "invalid" ? isInvalid(s)
    : s.approval.status === filter)) && matches(s));
  const review = d.review ?? d.sources.filter((s) => s.approval.status === "pending"
    || (s.approval.status === "approved" && !(s.assessment || {}).verified)).length;
  const add = d.editable ? addPanel(d, reload) : null;
  const names = Object.fromEntries(d.sources.map((s) => [s.id, s.name]));
  root.replaceChildren(h("div", { class: "wrap" },
    h("div", { class: "toolbar" }, h("h1", { style: { margin: 0, fontSize: "28px", letterSpacing: "-.02em" } }, "Data sources"),
      h("span", { class: "muted", style: { flex: 1 } }, "Approve each source before it is used. You can change a decision at any time."),
      add ? add.button : null),
    add ? add.panel : null,
    h("div", { class: "kpis" }, tile(d.total, "data sources in the registry"), tile(d.approved, "approved: fetched and published", "ok"),
      tile(d.pending, "pending: not used until you decide", "warnish"), tile(d.denied, "denied: never fetched", "badish"),
      tile(d.invalid || 0, "invalid: trial failed for days, stopped", d.invalid ? "badish" : ""),
      tile(review, "need your review (pending, or terms not yet verified)")),
    d.decisionsError ? h("p", { class: "held" }, `Your decisions can't be read right now (${d.decisionsError}), so nothing is treated as approved and the jobs stop.`) : null,
    d.editsError ? h("p", { class: "held" }, `Your edits to sources can't be read right now (${d.editsError}), so the list shows the registry as built, and editing is off until they can be read.`) : null,
    licenceNote(d.licence),
    h("p", { class: "muted" }, "Every ingestion job checks its source here before fetching anything, and the daily snapshot includes only approved sources, so denying a source also removes its records from the next snapshot, database and site. Each decision or edit asks, right here, for a fresh code from your authenticator. Edits change what this list says; a new source is fetched only once it's built and you approve it."),
    d.changes && d.changes.length ? h("details", { class: "history changes" }, h("summary", {}, `Your recent edits (${d.changes.length})`),
      h("ul", {}, ...d.changes.map((c) => h("li", {}, `${when(c.at)} · ${names[c.source] || c.source} · ${CHANGE[c.change] || c.change}`
        + (c.change === "edit" && c.fields.length ? `: ${c.fields.join(", ")}` : ""))))) : null,
    h("div", { class: "toolbar" }, ...FILTERS.map(([k, label]) => h("a", { class: `chip${k === filter ? " on" : ""}`,
      href: `#/sources/${k}${query ? "?q=" + encodeURIComponent(query) : ""}` }, label)),
      h("form", { class: "source-search", role: "search", onsubmit: (e) => {
        e.preventDefault();
        const q = e.target.elements.q.value.trim();
        location.hash = `#/sources/${filter}${q ? "?q=" + encodeURIComponent(q) : ""}`;
      } }, h("input", { name: "q", type: "search", value: query, placeholder: "Find a source: name, country, licence…",
        "aria-label": "Find a source" }))),
    words.length ? h("p", { class: "muted" }, `${shown.length} of ${d.sources.length} match “${query}”.`) : null,
    h("div", { class: "grid", style: { gap: "14px" } }, ...shown.map((s) => row(s, d, reload)))));
}
