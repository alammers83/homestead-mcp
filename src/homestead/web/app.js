// Homestead dashboard. Plain JS, no build step. Every value from the server is inserted
// with textContent (via h()), never as HTML.
"use strict";

const state = { summary: null, outdoor: null, garden: null, movies: null, tab: "today" };
const main = document.getElementById("main");

// ---------------------------------------------------------------- helpers

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const card = (title, extra, ...body) =>
  h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, title), extra || null), ...body);
const badge = (text, kind) => h("span", { class: `badge ${kind || text}` }, text);
const empty = (text) => h("p", { class: "empty" }, text);
const label = (s) => String(s).replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());

function section(result, render) {
  if (!result) return empty("Loading…");
  if (result.error) return h("p", { class: "error" }, result.error);
  return render(result.data);
}

function tz() { return state.summary?.config?.timezone; }
function when(iso, opts) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d)) return iso;
  return d.toLocaleString(undefined, { timeZone: tz(), month: "short", day: "numeric",
    hour: "numeric", minute: "2-digit", ...(opts || {}) });
}
function dayOnly(iso) { return iso && /^\d{4}-\d\d-\d\d$/.test(iso)
  ? new Date(iso + "T12:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric" }) : iso; }

let toastTimer;
function toast(msg, bad) {
  const t = document.getElementById("toast");
  t.textContent = msg; t.className = "toast" + (bad ? " bad" : ""); t.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, 3500);
}

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Homestead": "1" },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, opts);
  let data = {};
  try { data = await res.json(); } catch { /* not JSON */ }
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function act(tool, params, done) {
  try {
    await api("/api/action", { tool, params });
    toast(done || "Saved");
    await loadSummary();
    if (state.tab === "movies") await loadMovies();
    if (state.tab === "garden") await loadGarden();
  } catch (e) { toast(e.message, true); }
}

function formValues(form) {
  return Object.fromEntries([...new FormData(form).entries()].filter(([, v]) => v !== ""));
}

// ---------------------------------------------------------------- loading

async function loadSummary() {
  state.summary = await api("/api/summary");
  const c = state.summary.config;
  document.getElementById("subtitle").textContent =
    `${c.location} · ${new Date().toLocaleDateString(undefined, { timeZone: c.timezone, weekday: "long", month: "long", day: "numeric" })}`;
  const n = state.summary.approvals.length;
  const todayTab = document.querySelector('[data-tab="today"]');
  todayTab.replaceChildren("Today", n ? h("span", { class: "count" }, n) : "");
  render();
}
async function loadOutdoor(day, start, hours) {
  state.outdoorQuery = { day, start, hours };
  state.outdoor = null; render();
  try {
    state.outdoor = await api(`/api/outdoor?day=${encodeURIComponent(day)}&start_hour=${start}&duration_hours=${hours}`);
  } catch (e) { state.outdoor = { error: e.message }; }
  render();
}
async function loadGarden() {
  try { state.garden = await api("/api/garden"); } catch (e) { state.garden = { error: e.message }; }
  render();
}
async function loadMovies(query) {
  try { state.movies = await api("/api/movies" + (query || "")); } catch (e) { state.movies = { error: e.message }; }
  render();
}

function nextHourDefaults() {
  const now = new Date();
  const hour = Number(now.toLocaleString("en-US", { timeZone: tz(), hour: "numeric", hourCycle: "h23" }));
  // After 8pm there's no useful window left today: look at tomorrow morning instead.
  return hour >= 20 ? { day: "tomorrow", start: 8, hours: 2 } : { day: "today", start: Math.max(hour + 1, 5), hours: 2 };
}

// ---------------------------------------------------------------- views

function approvalsCard() {
  const list = state.summary.approvals;
  if (!list.length) return null;
  const describe = (r) => {
    const p = r.params || {};
    if (r.tool === "notify_sitter") return `Message to the sitter: “${p.message}”`;
    if (r.tool === "send_sitter_packet") return `Sitter packet for ${dayOnly(p.start_date)} – ${dayOnly(p.end_date)}`;
    if (r.tool === "request_reorder") return `Reorder ${p.quantity} × ${p.item}${p.note ? ` (${p.note})` : ""}`;
    return `${label(r.tool)} ${JSON.stringify(p)}`;
  };
  const decide = async (r, decision) => {
    let reason = "";
    if (decision === "approve" && !confirm(`Approve and run this now?\n\n${describe(r)}`)) return;
    if (decision === "deny") { reason = prompt("Reason (optional)") ?? null; if (reason === null) return; }
    try {
      const out = await api(`/api/approvals/${r.id}`, { decision, reason });
      toast(out.ok ? (decision === "approve" ? "Approved and done" : "Denied") : `Failed: ${out.request.error}`, !out.ok);
      await loadSummary();
    } catch (e) { toast(e.message, true); }
  };
  return h("section", { class: "card wide" },
    h("div", { class: "card-head" }, h("h2", {}, "Waiting for your approval"), badge(`${list.length} pending`, "warn")),
    list.map((r) => h("div", { class: "row" },
      h("div", { class: "grow" }, h("div", { class: "title" }, describe(r)),
        h("div", { class: "muted small" }, `Requested by Claude ${when(r.created_at)} · expires ${when(r.expires_at)} · ${r.id}`)),
      h("button", { class: "primary", onclick: () => decide(r, "approve") }, "Approve"),
      h("button", { class: "danger", onclick: () => decide(r, "deny") }, "Deny"))));
}

function localToday() { return new Date().toLocaleDateString("en-CA", { timeZone: tz() }); }

function careRow(i, showPet) {
  const kind = i.status === "overdue" ? "bad" : i.status === "ok" ? "ok" : "warn";
  const pet = state.summary.config.pets.find((p) => p.name === i.pet);
  const petKey = pet ? pet.key : i.pet;
  // On the Pets tab each task also gets "Set date…" to fix or backfill when it was last done.
  const setDate = showPet ? null : h("details", { class: "set-date" }, h("summary", {}, "Set date…"),
    h("form", { class: "inline", onsubmit: (e) => { e.preventDefault();
      const d = formValues(e.target).done_on;
      act("set_care_date", { pet: petKey, task: i.task, done_on: d }, `${i.label} for ${i.pet} set to ${dayOnly(d)}`); } },
      h("input", { type: "date", name: "done_on", max: localToday(), required: true }),
      h("button", { type: "submit" }, "Set")));
  return h("div", { class: "row" },
    h("div", { class: "grow" },
      h("div", { class: "title" }, showPet ? `${i.pet} · ${i.label}` : i.label),
      h("div", { class: "muted small" }, i.last_done ? `Last ${when(i.last_done, { hour: undefined, minute: undefined })} · next ${dayOnly(i.next_due)}` : "Never logged"),
      setDate),
    badge(i.status === "overdue" ? `${i.days_overdue}d overdue` : i.status, kind),
    h("button", { onclick: () => act("log_care", { pet: petKey, task: i.task }, `Logged ${i.label} for ${i.pet}`) }, "Done"));
}

function viewToday() {
  const s = state.summary;
  const out = [approvalsCard()];
  out.push(card("Needs attention", null, section(s.reminders, (r) => {
    const rows = [];
    for (const i of r.care) rows.push(careRow(i, true));
    for (const v of r.vaccines) rows.push(h("div", { class: "row" },
      h("div", { class: "grow" }, h("div", { class: "title" }, `${v.pet} · ${v.vaccine} vaccine`),
        h("div", { class: "muted small" }, `Due ${dayOnly(v.due_on)}`)), badge(v.status, v.status === "overdue" ? "bad" : "warn")));
    for (const x of r.supplies || []) rows.push(h("div", { class: "row" },
      h("div", { class: "grow" }, h("div", { class: "title" }, x.label),
        h("div", { class: "muted small" }, x.days_left !== undefined ? `About ${Math.round(x.days_left)} days left` : "Not counted yet")),
      badge(x.status, x.status === "ok" ? "ok" : x.status === "out" ? "bad" : "warn")));
    if (r.homecoming_prep?.length) rows.push(h("div", { class: "row" },
      h("div", { class: "grow" }, h("div", { class: "title" }, "Homecoming prep"),
        h("div", { class: "muted small" }, `${r.homecoming_prep.length} checklist items left`)),
      h("button", { onclick: () => { location.hash = "pets"; } }, "Open")));
    return rows.length ? rows : empty("All caught up.");
  })));

  const o = state.outdoor;
  out.push(card("Outdoors", h("a", { href: "#outdoors", class: "small" }, "Details"),
    !o ? empty("Checking the forecast…") : o.error ? h("p", { class: "error" }, o.error) :
      h("div", { class: "chips" }, Object.entries(o.activities).map(([key, r]) => {
        const act = s.config.activities.find((a) => a.key === key);
        return h("div", { class: "chip", onclick: () => { location.hash = "outdoors"; } },
          act ? act.label : key, r.error ? badge("?", "warn") : badge(r.data.verdict.replace("_", "-"), r.data.verdict));
      }), airChip(o.air)),
    o && !o.error ? h("p", { class: "muted small" }, `${state.outdoorQuery.day === "today" ? "Today" : "Tomorrow"}, ${state.outdoorQuery.hours}h from ${state.outdoorQuery.start}:00`) : null));

  if (s.config.has_garden) {
    const g = state.garden;
    out.push(card("Garden", h("a", { href: "#garden", class: "small" }, "Details"),
      !g ? empty("Checking recent rain…") : section(g.water, (w) => h("div", {},
        h("div", { class: "big" }, w.verdict === "YES" ? `Water ${w.inches}"` : w.verdict === "LIGHT" ? "Light water" : w.verdict === "WAIT" ? "Wait for rain" : "No need to water"),
        h("p", { class: "muted small" }, w.reasons[w.reasons.length - 1])))));
  }
  return h("div", { class: "grid" }, out);
}

function viewPets() {
  const s = state.summary;
  const out = [];
  const care = s.care.data?.items || [];
  const vaccines = s.vet.data?.vaccines || [];
  for (const pet of s.config.pets) {
    const w = s.weights[pet.key]?.data;
    const weightForm = h("form", { class: "inline", onsubmit: (e) => { e.preventDefault();
      const v = formValues(e.target); act("log_weight", { pet: pet.key, weight_lb: Number(v.lb) }, `Logged ${pet.name}'s weight`); } },
      h("input", { type: "number", name: "lb", step: "0.1", min: "0.5", placeholder: "lb", required: true }),
      h("button", { type: "submit" }, "Log weight"));
    const vaxForm = h("form", { class: "inline", onsubmit: (e) => { e.preventDefault();
      const v = formValues(e.target); act("record_vaccine", { pet: pet.key, vaccine: v.vaccine, given_on: v.given_on || "today", valid_months: Number(v.months) }, "Vaccine recorded"); } },
      h("input", { name: "vaccine", placeholder: "Vaccine (e.g. rabies)", required: true }),
      h("input", { type: "date", name: "given_on" }),
      h("select", { name: "months" }, h("option", { value: "12" }, "1 year"), h("option", { value: "36" }, "3 years"), h("option", { value: "6" }, "6 months")),
      h("button", { type: "submit" }, "Add"));
    const visitForm = h("form", { onsubmit: (e) => { e.preventDefault();
      const v = formValues(e.target); act("log_vet_visit", { pet: pet.key, reason: v.reason, visit_date: v.date || "today", notes: v.notes || "", weight_lb: Number(v.lb || 0) }, "Vet visit recorded"); } },
      h("div", { class: "inline-fields" }, h("input", { name: "reason", placeholder: "Reason", required: true }),
        h("input", { type: "date", name: "date" }), h("input", { type: "number", name: "lb", step: "0.1", placeholder: "Weight lb" })),
      h("textarea", { name: "notes", rows: "2", placeholder: "Notes" }), h("button", { type: "submit" }, "Save visit"));
    const petVax = vaccines.filter((v) => v.pet === pet.name);
    const lastVisit = s.vet.data?.last_visits?.[pet.name];
    out.push(card(pet.name, h("span", { class: "muted small" }, pet.species),
      care.filter((i) => i.pet === pet.name).map((i) => careRow(i, false)),
      h("h3", {}, "Weight"),
      w?.latest_lb ? h("p", {}, `${w.latest_lb} lb`, h("span", { class: "muted small" },
        ` on ${dayOnly(w.weighed_on)}${w.change_30d_lb != null ? ` · ${w.change_30d_lb >= 0 ? "+" : ""}${w.change_30d_lb} lb / 30d` : ""}`)) : empty("No weights yet."),
      (w?.flags || []).map((f) => h("p", { class: "small warn-text" }, f)),
      weightForm,
      h("h3", {}, "Vaccines"),
      petVax.length ? h("ul", { class: "plain" }, petVax.map((v) => h("li", {}, `${v.vaccine} · due ${dayOnly(v.due_on)} `, badge(v.status, v.status === "ok" ? "ok" : v.status === "overdue" ? "bad" : "warn")))) : empty("None recorded."),
      h("details", {}, h("summary", {}, "Add vaccine"), vaxForm),
      h("details", {}, h("summary", {}, lastVisit ? `Vet visits · last ${dayOnly(lastVisit.on)}, ${lastVisit.reason}` : "Log a vet visit"), visitForm)));
  }

  if (s.supplies) out.push(card("Supplies", null, section(s.supplies, (d) => h("table", {},
    h("tr", {}, h("th", {}, "Item"), h("th", {}, "Left"), h("th", {}, ""), h("th", {}, "Count now")),
    d.items.map((x) => h("tr", {},
      h("td", {}, x.label, h("div", { class: "muted small" }, `${x.daily_use} ${x.unit}/day`)),
      h("td", {}, x.estimated_left !== undefined ? `${x.estimated_left} ${x.unit}` : "—",
        x.days_left !== undefined ? h("div", { class: "muted small" }, `${Math.round(x.days_left)} days`) : null),
      h("td", {}, badge(x.status, x.status === "ok" ? "ok" : x.status === "out" ? "bad" : "warn")),
      h("td", {}, h("form", { class: "inline", onsubmit: (e) => { e.preventDefault();
        act("record_stock", { item: x.item, quantity: Number(formValues(e.target).q) }, `Counted ${x.label}`); } },
        h("input", { type: "number", name: "q", step: "any", min: "0", required: true, class: "w80" }),
        h("button", { type: "submit" }, "Save")))))))));

  if (s.homecoming) out.push(card("Homecoming", null, section(s.homecoming, (d) => h("div", {},
    h("p", {}, `${d.pet} arrives ${d.arrival === "not set" ? "(date not set)" : dayOnly(d.arrival)}`,
      d.current_stage ? h("span", { class: "muted" }, ` · ${d.current_stage}`) : null),
    h("h3", {}, `Checklist · ${d.checklist.filter((c) => c.done).length}/${d.checklist.length}`),
    h("ul", { class: "plain" }, d.checklist.map((c) => h("li", {}, h("label", {},
      h("input", { type: "checkbox", checked: c.done, onchange: (e) => act("check_off_homecoming", { item: c.item, done: e.target.checked }) }),
      " ", c.label)))),
    h("details", {}, h("summary", {}, "Introduction plan"),
      d.plan.map((st) => h("div", {}, h("h3", {}, `${st.stage} · ${st.days}${st.from ? ` (${dayOnly(st.from)})` : ""}`),
        h("ul", { class: "reasons" }, st.steps.map((x) => h("li", {}, x))))),
      h("h3", {}, "Slow down if you see"), h("ul", { class: "reasons" }, d.stop_signs.map((x) => h("li", {}, x))))))));

  const vet = s.vet.data?.vet;
  if (vet) out.push(card("Vet", null, h("p", {}, vet.name, vet.phone ? ` · ${vet.phone}` : ""),
    vet.emergency ? h("p", { class: "muted small" }, `Emergency: ${vet.emergency}`) : null));
  return h("div", { class: "grid" }, out);
}

function aqiKind(aqi) { return aqi <= 50 ? "ok" : aqi <= 100 ? "warn" : "bad"; }

function airChip(air) {
  const d = air?.data;
  if (!d || !Array.isArray(d.aqi) || !d.aqi.length) return null;
  const worst = d.aqi.reduce((a, b) => (b.aqi > a.aqi ? b : a));
  return h("div", { class: "chip", onclick: () => { location.hash = "outdoors"; } }, "Air", badge(`AQI ${worst.aqi}`, aqiKind(worst.aqi)));
}

function airCard(air) {
  return card("Air & pollen", air?.data?.aqi_source ? h("span", { class: "muted small" }, air.data.aqi_source) : null,
    section(air, (d) => {
      const rows = [];
      if (typeof d.aqi === "string") rows.push(h("p", { class: "muted" }, d.aqi === "not configured" ? "Air quality isn't set up (needs the Google Maps or AirNow key)." : d.aqi));
      else for (const r of d.aqi) rows.push(h("div", { class: "row" },
        h("div", { class: "grow" }, h("div", { class: "title" }, label(r.kind)),
          h("div", { class: "muted small" }, `${r.category} · ${String(r.pollutant).toUpperCase()}`)),
        badge(`AQI ${r.aqi}`, aqiKind(r.aqi))));
      rows.push(h("h3", {}, "Pollen"));
      if (typeof d.pollen === "string") rows.push(h("p", { class: "muted small" }, d.pollen === "not configured" ? "Pollen isn't set up." : d.pollen));
      else rows.push(h("ul", { class: "plain" }, d.pollen.map((p) => h("li", {}, `${p.plant} `,
        badge(`${p.category} (${p.index}/5)`, p.index >= 4 ? "bad" : p.index >= 3 ? "warn" : "ok")))));
      if (d.flags?.length) rows.push(h("ul", { class: "reasons" }, d.flags.map((f) => h("li", {}, f))));
      return h("div", {}, rows);
    }));
}

function viewOutdoors() {
  const q = state.outdoorQuery || nextHourDefaults();
  const hours = [...Array(18).keys()].map((i) => i + 5);
  const controls = h("form", { class: "controls", onsubmit: (e) => { e.preventDefault();
    const v = formValues(e.target); loadOutdoor(v.day, Number(v.start), Number(v.hours)); } },
    h("select", { name: "day", value: q.day }, h("option", { value: "today" }, "Today"), h("option", { value: "tomorrow" }, "Tomorrow")),
    h("select", { name: "start" }, hours.map((x) => h("option", { value: String(x), selected: x === q.start }, `${((x + 11) % 12) + 1}${x < 12 ? "am" : "pm"}`))),
    h("select", { name: "hours" }, [1, 2, 3, 4, 6].map((x) => h("option", { value: String(x), selected: x === q.hours }, `${x} hour${x > 1 ? "s" : ""}`))),
    h("button", { class: "primary", type: "submit" }, "Check"));
  controls.querySelector('[name="day"]').value = q.day;
  const o = state.outdoor;
  if (!o) return h("div", {}, controls, empty("Checking the forecast…"));
  if (o.error) return h("div", {}, controls, h("p", { class: "error" }, o.error));
  const cards = Object.entries(o.activities).map(([key, r]) => {
    const name = state.summary.config.activities.find((a) => a.key === key)?.label || key;
    return card(name, r.data ? badge(r.data.verdict.replace("_", "-"), r.data.verdict) : null,
      section(r, (d) => h("div", {}, h("p", { class: "muted small" }, d.window),
        h("ul", { class: "reasons" }, d.reasons.map((x) => h("li", {}, x))),
        d.hours.length ? h("details", {}, h("summary", {}, "Hour by hour"), h("table", {},
          h("tr", {}, ["Time", "Temp", "Wind", "Rain", d.hours[0].pavement_est_f !== undefined ? "Pavement" : null, "Sky"].filter(Boolean).map((x) => h("th", {}, x))),
          d.hours.map((hr) => h("tr", {}, h("td", {}, hr.time), h("td", {}, `${hr.temp_f}°`), h("td", {}, `${hr.wind_mph} mph`),
            h("td", {}, `${hr.precip_pct}%`), hr.pavement_est_f !== undefined ? h("td", {}, `${hr.pavement_est_f}°`) : null, h("td", {}, hr.summary))))) : null,
        d.river ? h("p", { class: "muted small" }, `River: ${Math.round(d.river.value).toLocaleString()} ${d.river.unit}`) : null)));
  });
  cards.push(airCard(o.air));
  cards.push(card("Daylight", null, section(o.daylight, (d) => h("table", {},
    ["civil_dawn", "sunrise", "sunset", "civil_dusk"].map((k) => h("tr", {}, h("td", {}, label(k)), h("td", {}, d[k] || "—")))))));
  if (o.tides) cards.push(card("Tides", null, section(o.tides, (d) => h("div", {}, h("p", { class: "muted small" }, d.station),
    h("table", {}, d.tides.map((t) => h("tr", {}, h("td", {}, t.time), h("td", {}, label(t.kind)), h("td", {}, `${t.value} ${t.unit}`))))))));
  if (o.trails) cards.push(card("Trails with the dogs", null, section(o.trails, (d) => h("div", {},
    d.warning ? h("p", { class: "error" }, d.warning) : null,
    d.suggestions.length ? d.suggestions.map((t) => h("div", { class: "row" }, h("div", { class: "grow" },
      h("div", { class: "title" }, t.trail), h("div", { class: "muted small" }, `${t.miles} mi · ${t.why}`)))) : empty("No trail fits this window.")))));
  return h("div", {}, controls, h("div", { class: "grid" }, cards));
}

function viewGarden() {
  const g = state.garden;
  if (!state.summary.config.has_garden) return empty("No garden section in your household config.");
  if (!g) return empty("Loading…");
  if (g.error) return h("p", { class: "error" }, g.error);
  const beds = state.summary.config.beds;
  const waterForm = h("form", { class: "inline", onsubmit: (e) => { e.preventDefault();
    const v = formValues(e.target); act("log_watering", { inches: Number(v.inches), bed: v.bed || "", watered_on: v.date || "today" }, "Watering logged"); } },
    beds.length ? h("select", { name: "bed" }, h("option", { value: "" }, "All beds"), beds.map((b) => h("option", { value: b }, label(b)))) : null,
    h("select", { name: "inches" }, [["0.25", '¼"'], ["0.5", '½"'], ["1", '1"']].map(([v, t]) => h("option", { value: v, selected: v === "0.5" }, t))),
    h("input", { type: "date", name: "date" }),
    h("button", { type: "submit", class: "primary" }, "Log watering"));
  const calRow = (r) => h("div", { class: "row" }, h("div", { class: "grow" }, h("div", { class: "title" }, `${r.crop} · ${r.action}`),
    h("div", { class: "muted small" }, `${dayOnly(r.from)} – ${dayOnly(r.to)}`)));
  return h("div", { class: "grid" },
    card("Water today?", null, section(g.water, (w) => h("div", {},
      h("div", { class: "big" }, { YES: `Yes, about ${w.inches}"`, LIGHT: "A light watering", WAIT: "Wait, rain is coming", NO: "No" }[w.verdict]),
      w.inches ? h("p", { class: "muted small" }, `≈ ${w.gallons_per_10sqft} gallons per 10 sq ft`) : null,
      h("ul", { class: "reasons" }, w.reasons.map((x) => h("li", {}, x))))), waterForm),
    card("Planting calendar", null, section(g.calendar, (c) => h("div", {},
      h("p", { class: "muted small" }, `Frost dates: last ${dayOnly(c.frost_dates.last_spring)}, first ${dayOnly(c.frost_dates.first_fall)}`),
      h("h3", {}, "Now"), c.now.length ? c.now.map(calRow) : empty("Nothing in its window right now."),
      h("h3", {}, "Coming up"), c.coming_up.length ? c.coming_up.map(calRow) : empty("Nothing in the next 6 weeks.")))));
}

function movieWhere(w) {
  if (!w) return null;
  const mine = new Set(w.on_your_services || []);
  if (!w.stream.length && !w.rent.length) return h("div", { class: "muted small" }, "Not streaming right now");
  return h("div", { class: "small" }, w.stream.map((s) => h("span", { class: `badge tag ${mine.has(s) ? "ok" : ""}` }, s)),
    w.rent.length ? h("span", { class: "muted" }, ` rent: ${w.rent.slice(0, 3).join(", ")}`) : null);
}

function viewMovies() {
  if (!state.summary.config.has_movies) return card("Horror watchlist", null,
    h("p", {}, "Movies need a TMDB token. Add it to Secret Manager as homestead-tmdb-key and list \"tmdb\" in enabled_api_keys (see the README)."));
  const m = state.movies;
  const search = h("form", { class: "controls", onsubmit: (e) => { e.preventDefault();
    const v = formValues(e.target); if (v.q) loadMovies(`?search=${encodeURIComponent(v.q)}`); } },
    h("input", { name: "q", placeholder: "Search a title…", class: "grow-input" }),
    h("button", { type: "submit" }, "Search"),
    h("button", { type: "button", onclick: () => loadMovies("") }, "Watchlist"),
    h("button", { type: "button", class: "primary", onclick: () => loadMovies("?picks=1") }, "Suggest horror"));
  if (!m) return h("div", {}, search, empty("Loading…"));
  if (m.error) return h("div", {}, search, h("p", { class: "error" }, m.error));
  const data = m.data;
  const addBtn = (r) => h("button", { onclick: () => act("add_to_watchlist", { tmdb_id: r.tmdb_id }, `Added ${r.title}`) }, "Add");
  const resultRow = (r) => h("div", { class: "row" }, h("div", { class: "grow" },
    h("div", { class: "title" }, `${r.title}${r.year ? ` (${r.year})` : ""}`, h("span", { class: "muted small" }, ` ★ ${r.rating}`)),
    h("div", { class: "muted small" }, r.overview), movieWhere(r.where)), addBtn(r));
  if (data.results) return h("div", {}, search, card("Search results", null, data.results.length ? data.results.map(resultRow) : empty("No matches.")));
  if (data.picks) return h("div", {}, search, card("Horror picks", h("span", { class: "muted small" }, `${data.days_until_halloween} days to Halloween`),
    data.picks.length ? data.picks.map(resultRow) : empty("Nothing new to suggest.")), h("p", { class: "muted small" }, data.attribution));
  const watchRow = (r) => h("div", { class: "row" }, h("div", { class: "grow" },
    h("div", { class: "title" }, `${r.title}${r.year ? ` (${r.year})` : ""}`), r.note ? h("div", { class: "muted small" }, r.note) : null, movieWhere(r.where)),
    h("select", { onchange: (e) => { if (e.target.value) act("mark_watched", { tmdb_id: r.tmdb_id, rating: Number(e.target.value) }, `Marked ${r.title} watched`); } },
      h("option", { value: "" }, "Watched…"), [5, 4, 3, 2, 1].map((n) => h("option", { value: String(n) }, "★".repeat(n))), h("option", { value: "0" }, "No rating")),
    h("button", { class: "ghost", onclick: () => act("remove_from_watchlist", { tmdb_id: r.tmdb_id }, `Removed ${r.title}`) }, "Remove"));
  const acct = m.account;
  const accountCards = !acct ? [] : acct.error ? [card("Your TMDB account", null, h("p", { class: "error" }, acct.error))] : [
    card("Your TMDB watchlist", h("span", { class: "muted small" }, `${acct.data.watchlist.length} films`),
      acct.data.watchlist.length ? acct.data.watchlist.map((r) => h("div", { class: "row" }, h("div", { class: "grow" },
        h("div", { class: "title" }, `${r.title}${r.year ? ` (${r.year})` : ""}`), movieWhere(r.where)))) : empty("Your TMDB watchlist is empty.")),
    card("Your TMDB ratings", h("span", { class: "muted small" }, `${acct.data.rated.length} rated`),
      acct.data.rated.length ? acct.data.rated.map((r) => h("div", { class: "row" }, h("div", { class: "grow" },
        h("div", { class: "title" }, `${r.title}${r.year ? ` (${r.year})` : ""}`),
        r.rated_at ? h("div", { class: "muted small" }, `Rated ${when(r.rated_at, { hour: undefined, minute: undefined, year: "numeric" })}`) : null),
        h("span", { class: "badge ok" }, r.your_rating != null ? `${r.your_rating}/10` : "—"))) : empty("No ratings yet.")),
  ];
  return h("div", {}, search, h("div", { class: "grid" }, ...accountCards,
    card(acct ? "Homestead list" : "To watch", h("span", { class: "muted small" }, `${data.days_until_halloween} days to Halloween`),
      data.to_watch.length ? data.to_watch.map(watchRow) : empty("Your watchlist is empty. Search or ask for suggestions.")),
    card("Watched", null, (data.watched || []).length ? data.watched.map((r) => h("div", { class: "row" },
      h("div", { class: "grow" }, h("div", { class: "title" }, `${r.title}${r.year ? ` (${r.year})` : ""}`),
        r.watched_note ? h("div", { class: "muted small" }, r.watched_note) : null),
      h("span", {}, r.rating ? "★".repeat(r.rating) : "—"))) : empty("Nothing yet."))),
    h("p", { class: "muted small" }, data.attribution));
}

function viewActivity() {
  const rows = state.summary.activity;
  return card("Recent activity", h("span", { class: "muted small" }, "Every tool call, by Claude or by you"),
    rows.length ? h("table", {}, h("tr", {}, ["When", "What", "Who", "Result"].map((x) => h("th", {}, x))),
      rows.map((e) => h("tr", {}, h("td", {}, when(e.ts)), h("td", {}, label(e.tool)),
        h("td", {}, { agent: "Claude", "human-cli": "You (CLI)", "human-ui": "You (app)" }[e.actor] || e.actor),
        h("td", {}, badge(e.outcome))))) : empty("Nothing yet."));
}

const VIEWS = { today: viewToday, pets: viewPets, outdoors: viewOutdoors, garden: viewGarden, movies: viewMovies, activity: viewActivity };

function render() {
  if (!state.summary) return;
  for (const a of document.querySelectorAll("#tabs a")) a.classList.toggle("active", a.dataset.tab === state.tab);
  main.replaceChildren(VIEWS[state.tab]());
}

// ---------------------------------------------------------------- start

function route() {
  const tab = location.hash.slice(1);
  state.tab = VIEWS[tab] ? tab : "today";
  if (state.tab === "movies" && !state.movies && state.summary?.config.has_movies) loadMovies("");
  render();
}

async function refreshAll() {
  try {
    await loadSummary();
  } catch (e) {
    main.replaceChildren(card("Can't reach Homestead", null, h("p", { class: "error" }, e.message),
      h("p", { class: "muted small" }, "Is the gcloud proxy running? gcloud run services proxy homestead --region us-east4 --port 8080")));
    return;
  }
  const q = state.outdoorQuery || nextHourDefaults();
  loadOutdoor(q.day, q.start, q.hours);
  if (state.summary.config.has_garden) loadGarden();
  if (state.tab === "movies" && state.summary.config.has_movies) loadMovies("");
}

window.addEventListener("hashchange", route);
document.getElementById("refresh").addEventListener("click", refreshAll);
route();
refreshAll();
