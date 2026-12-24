const $ = (id) => document.getElementById(id);
const form = $("settings");
let settings = null;

async function ask(url, body) {
  const r = await fetch(url, body && { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || "The Travel service didn't answer properly");
  return d;
}
function el(tag, props = {}, ...kids) {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...kids);
  return e;
}
const at = (o, path) => path.split(".").reduce((x, k) => x?.[k], o);
function put(o, path, v) {
  const keys = path.split(".");
  keys.slice(0, -1).reduce((x, k) => (x[k] ??= {}), o)[keys.at(-1)] = v;
}

function field(label, key, value, more = {}) {
  const input = el("input", { value: value ?? "", ...more });
  input.dataset.key = key;
  return el("label", {}, label, input);
}
function tick(label, key, on) {
  const input = el("input", { type: "checkbox", checked: on });
  input.dataset.key = key;
  return el("label", { className: "tick" }, input, label);
}
function item(id, ticks, ...fields) {
  const box = el("div", { className: "item" }, el("div", { className: "grid" }, ...fields),
    el("div", { className: "row" }, ticks, el("button", { type: "button", textContent: "Remove", onclick: () => box.remove() })));
  box.dataset.id = id || "";
  return box;
}
const place = (p = {}) => item(p.id, tick("Show this journey", "enabled", p.enabled !== false),
  field("Name", "name", p.name, { placeholder: "Work" }), field("Address, postcode or 51.51, -0.13", "address", p.address));
const route = (r = {}) => item("", tick("Weekdays only", "weekdaysOnly", r.weekdaysOnly !== false),
  field("Route number", "line", r.line, { placeholder: "25" }), field("Company code (from bustimes.org)", "operator", r.operator),
  field("Name of your stop", "stopName", r.stopName), field("Times (empty: all day)", "windows", (r.windows || []).join(", "), { placeholder: "07:00-09:00, 15:00-17:00" }),
  field("Stop latitude (empty: home)", "stopLat", r.stopLat), field("Stop longitude (empty: home)", "stopLon", r.stopLon),
  field("Only buses going to (empty: both ways)", "dashboardTo", r.dashboardTo));

function show(s) {
  settings = s;
  for (const i of form.querySelectorAll("[name]")) {
    const v = at(s, i.name);
    i.value = v === "__saved__" ? "" : v ?? "";
    if (i.type === "password") i.placeholder = v === "__saved__" ? "saved (type to replace)" : "paste your key";
  }
  $("places").replaceChildren(...s.traffic.destinations.map(place));
  $("routes").replaceChildren(...s.bus.routes.map(route));
}
const read = (box) => Object.fromEntries([["id", box.dataset.id], ...[...box.querySelectorAll("[data-key]")]
  .map((i) => [i.dataset.key, i.type === "checkbox" ? i.checked : i.value])]);

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const s = {};
  for (const i of form.querySelectorAll("[name]")) put(s, i.name, i.type === "password" && !i.value ? at(settings, i.name) : i.value);
  s.traffic.destinations = [...$("places").children].map(read);
  s.bus.routes = [...$("routes").children].map(read).map((r) => ({ ...r, windows: r.windows.split(",").map((w) => w.trim()).filter(Boolean) }));
  $("said").className = "";
  $("said").textContent = "Saving...";
  try {
    show(await ask("/api/settings", s));
    $("said").textContent = "Saved";
    now();
  } catch (err) {
    $("said").className = "bad";
    $("said").textContent = err.message;
  }
});
$("add-place").onclick = () => $("places").append(place());
$("add-route").onclick = () => $("routes").append(route({ weekdaysOnly: false }));

const line = (a, b, bad) => el("div", { className: `line${bad ? " bad" : ""}` }, el("span", { textContent: a }), el("span", { textContent: b }));
async function now() {
  const [t, b] = await Promise.all(["/api/traffic", "/api/bus?any=1"].map((u) => ask(u).catch((e) => ({ error: e.message }))));
  $("journeys").replaceChildren(...(t.error ? [line("Journeys", t.error, true)] : t.configured === false ? [line("Journeys", "Add a TomTom key, your home and a place below")]
    : t.journeys.map((j) => (j.error ? line(j.name, j.error, true) : line(j.title, `${j.minutes} min (usually ${j.usualMinutes})`)))));
  $("buses").replaceChildren(...(b.error ? [line("Buses", b.error, true)] : b.configured === false ? [line("Buses", "Add a key and a route below")]
    : b.routes.map((r) => {
      if (r.error) return line(`Route ${r.line}`, r.error, true);
      const n = r.buses.find((x) => x.coming !== false);
      return line(`Route ${r.line}`, n ? (n.expected ? `due ${n.expected}` : `${n.km} km away`) : r.buses.length ? "gone past" : "no bus reporting");
    })));
}
ask("/api/settings").then(show).catch((e) => { $("said").className = "bad"; $("said").textContent = e.message; });
now();
setInterval(() => document.hidden || now(), 60000);
