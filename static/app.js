// Family wine & spirits list: offline-first phone app.
// Everything is saved on the phone first (IndexedDB), then sent to the home
// server by /api/sync whenever it can be reached.

const VERDICTS = {
  love: { label: "Loved it", icon: "♥" },
  fine: { label: "It's fine", icon: "~" },
  skip: { label: "Not for me", icon: "✕" },
};
// A rating is a score from 1 to 10, grouped into three verdicts for the filters.
const MID_SCORE = { skip: 3, fine: 6, love: 9 };
const verdictFor = (score) => (score >= 8 ? "love" : score >= 5 ? "fine" : score >= 1 ? "skip" : "");
// Ratings made before scores (or on a phone with the old app) only have a verdict.
const scoreOf = (r) => Number(r?.score) || MID_SCORE[r?.verdict] || 0;
const SYNC_EVERY_MS = 30000;
// Wines and spirits share the same fields: for a spirit, "winery" is the distillery
// and "type" is the spirit type. Age and ABV are only shown for spirits.
const WINE_FIELDS = ["name", "winery", "year", "type", "grape", "age", "abv"];
const TYPES = {
  wine: ["Red", "White", "Rosé", "Sparkling", "Dessert", "Other"],
  spirit: ["Bourbon", "Rye", "Scotch", "Irish Whiskey", "Japanese Whisky", "Other Whiskey",
           "Tequila", "Mezcal", "Gin", "Vodka", "Rum", "Brandy", "Cognac", "Liqueur", "Other"],
};
const categoryOf = (w) => (w?.category === "spirit" ? "spirit" : "wine");
// "45", "45%", "90 proof" -> "45"; anything else -> "" (same rule as the server)
function cleanAbv(raw) {
  let t = String(raw ?? "").toLowerCase().replace(/%|abv/g, "").trim();
  const proof = t.includes("proof");
  t = t.replace("proof", "").trim();
  if (!/^\d+(\.\d+)?$/.test(t)) return "";
  let n = Number(t);
  if (proof) n /= 2;
  if (!(n > 0 && n <= 100)) return "";
  return String(Math.round(n * 10) / 10);
}
const abvText = (abv) => (abv ? `${abv}% · ${Math.round(Number(abv) * 20) / 10} proof` : "");
const PRICE_BANDS = {
  "": () => true,
  "u15": (p) => p < 15,
  "15-25": (p) => p >= 15 && p < 25,
  "25-50": (p) => p >= 25 && p < 50,
  "50+": (p) => p >= 50,
  "none": (p) => Number.isNaN(p),
};

// ------------------------------------------------------------ storage
const db = {
  _p: null,
  open() {
    if (!this._p) {
      this._p = new Promise((resolve, reject) => {
        const req = indexedDB.open("wine-list", 1);
        req.onupgradeneeded = () => req.result.createObjectStore("kv");
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error);
      });
    }
    return this._p;
  },
  async get(key, fallback) {
    const d = await this.open();
    return new Promise((resolve, reject) => {
      const req = d.transaction("kv").objectStore("kv").get(key);
      req.onsuccess = () => resolve(req.result === undefined ? fallback : req.result);
      req.onerror = () => reject(req.error);
    });
  },
  async set(key, value) {
    const d = await this.open();
    return new Promise((resolve, reject) => {
      const tx = d.transaction("kv", "readwrite");
      tx.objectStore("kv").put(value, key);
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  },
};

const state = {
  me: "",
  wines: {},      // id -> wine
  ratings: {},    // "wineId|person" -> rating
  outbox: { wines: {}, ratings: {} },
  rev: 0,
  people: [],
  labelReading: false,
  priceLookup: false,
  lastSync: null,
  syncing: false,
  online: false,
  filter: "all",
  query: "",
  category: "",   // "" = wine and spirits
  type: "",       // "" = any type
  priceBand: "",  // a key of PRICE_BANDS
  sort: "newest",
};

async function load() {
  state.me = await db.get("me", "");
  state.wines = await db.get("wines", {});
  state.ratings = await db.get("ratings", {});
  state.outbox = await db.get("outbox", { wines: {}, ratings: {} });
  state.rev = await db.get("rev", 0);
  state.people = await db.get("people", []);
  state.lastSync = await db.get("lastSync", null);
}

async function persist() {
  await Promise.all([
    db.set("wines", state.wines),
    db.set("ratings", state.ratings),
    db.set("outbox", state.outbox),
    db.set("rev", state.rev),
    db.set("people", state.people),
    db.set("lastSync", state.lastSync),
  ]);
}

const nowIso = () => new Date().toISOString();
const newId = () =>
  (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2));
const ratingKey = (wineId, person) => `${wineId}|${person}`;
const normalizePerson = (n) => {
  n = (n || "").trim().replace(/\s+/g, " ").slice(0, 40);
  return n ? n[0].toUpperCase() + n.slice(1) : "";
};

// ------------------------------------------------------------ changes
async function saveWine(fields, photoData) {
  const t = nowIso();
  const existing = fields.id && state.wines[fields.id];
  const wine = {
    ...(existing || { id: newId(), created_at: t, added_by: state.me, photo: "", deleted: 0 }),
    ...fields,
    updated_at: t,
  };
  if (!wine.id) wine.id = newId();
  if (photoData) wine.local_photo = photoData;
  state.wines[wine.id] = wine;
  const outgoing = { ...wine };
  delete outgoing.local_photo;
  if (photoData) outgoing.photo_data = photoData;
  else if (state.outbox.wines[wine.id]?.photo_data) outgoing.photo_data = state.outbox.wines[wine.id].photo_data;
  state.outbox.wines[wine.id] = outgoing;
  await persist();
  return wine;
}

async function deleteWine(id) {
  const w = state.wines[id];
  if (!w) return;
  await saveWine({ ...w, deleted: 1 });
}

async function rate(wineId, score, note) {
  const key = ratingKey(wineId, state.me);
  const prev = state.ratings[key] || {};
  score = score === undefined ? scoreOf(prev) : score;
  const r = {
    wine_id: wineId,
    person: state.me,
    score,
    verdict: verdictFor(score),
    note: note === undefined ? prev.note || "" : note,
    updated_at: nowIso(),
  };
  state.ratings[key] = r;
  state.outbox.ratings[key] = r;
  await persist();
}

const pendingCount = () =>
  Object.keys(state.outbox.wines).length + Object.keys(state.outbox.ratings).length;

// ------------------------------------------------------------ sync
async function sync() {
  if (state.syncing || !state.me) return;
  state.syncing = true;
  renderPill();
  const sentWines = { ...state.outbox.wines };
  const sentRatings = { ...state.outbox.ratings };
  try {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 20000);
    const res = await fetch("/api/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        since: state.rev,
        wines: Object.values(sentWines),
        ratings: Object.values(sentRatings),
      }),
      signal: ctrl.signal,
      cache: "no-store",
    });
    clearTimeout(timer);
    if (!res.ok) throw new Error(`sync ${res.status}`);
    const data = await res.json();

    // Drop what the server now has, unless it was edited again while we waited.
    for (const [id, w] of Object.entries(sentWines)) {
      if (state.outbox.wines[id]?.updated_at === w.updated_at) delete state.outbox.wines[id];
    }
    for (const [k, r] of Object.entries(sentRatings)) {
      if (state.outbox.ratings[k]?.updated_at === r.updated_at) delete state.outbox.ratings[k];
    }
    // Take the server's rows, except where this phone has a newer unsent change.
    for (const w of data.wines) {
      if (state.outbox.wines[w.id]) continue;
      const local = state.wines[w.id];
      state.wines[w.id] = { ...w, local_photo: w.photo ? undefined : local?.local_photo };
    }
    for (const r of data.ratings) {
      const k = ratingKey(r.wine_id, r.person);
      if (state.outbox.ratings[k]) continue;
      state.ratings[k] = r;
    }
    state.rev = data.rev;
    state.lastSync = nowIso();
    state.online = true;
    await persist();
    refreshConfig();
  } catch (e) {
    state.online = false;
  } finally {
    state.syncing = false;
    render();
  }
}

async function refreshConfig() {
  try {
    const res = await fetch("/api/config", { cache: "no-store" });
    if (!res.ok) return;
    const cfg = await res.json();
    state.labelReading = !!cfg.label_reading;
    state.priceLookup = !!cfg.price_lookup;
    const names = new Set([...state.people, ...cfg.people]);
    state.people = [...names].filter(Boolean).sort();
    await db.set("people", state.people);
    await db.set("labelReading", state.labelReading);
    await db.set("priceLookup", state.priceLookup);
  } catch (_) { /* offline */ }
}

// ------------------------------------------------------------ helpers
const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function ratingsFor(wineId) {
  return Object.values(state.ratings).filter((r) => r.wine_id === wineId && r.verdict);
}

const priceOf = (w) => (w.price ? parseFloat(w.price) : NaN);
const money = (p) => `$${Number(p).toFixed(2)}`;

// The family's average score; unrated bottles count as 0 so they sort last.
function familyScore(wineId) {
  const rs = ratingsFor(wineId);
  return rs.length ? rs.reduce((sum, r) => sum + scoreOf(r), 0) / rs.length : 0;
}

// Ten buttons, colored by group, with the chosen one highlighted.
function scaleHtml(selected, action) {
  return Array.from({ length: 10 }, (_, i) => {
    const n = i + 1;
    return `<button type="button" class="s s-${verdictFor(n)} ${n === selected ? "on" : ""}" data-action="${action}" data-score="${n}" aria-label="${n} out of 10, ${VERDICTS[verdictFor(n)].label}">${n}</button>`;
  }).join("");
}
const scoreLabel = (score) => (score ? `${score}/10 · ${VERDICTS[verdictFor(score)].label}` : "");

const SORTS = {
  newest: (a, b) => (b.created_at || "").localeCompare(a.created_at || ""),
  "price-low": (a, b) => byPrice(a, b, 1),
  "price-high": (a, b) => byPrice(a, b, -1),
  name: (a, b) => (a.name || a.winery || "").localeCompare(b.name || b.winery || ""),
  year: (a, b) => (b.year || "").localeCompare(a.year || ""),
  family: (a, b) => familyScore(b.id) - familyScore(a.id) || SORTS.newest(a, b),
};
// Bottles without a price always go last, whichever way prices are sorted.
function byPrice(a, b, dir) {
  const pa = priceOf(a), pb = priceOf(b);
  if (Number.isNaN(pa) || Number.isNaN(pb)) return Number.isNaN(pa) - Number.isNaN(pb);
  return (pa - pb) * dir;
}

function visibleWines() {
  const q = state.query.trim().toLowerCase();
  return Object.values(state.wines)
    .filter((w) => !w.deleted)
    .filter((w) => !q || [w.name, w.winery, w.grape, w.type, w.year, w.age, w.added_by].join(" ").toLowerCase().includes(q))
    .filter((w) => !state.category || categoryOf(w) === state.category)
    .filter((w) => !state.type || `${categoryOf(w)}:${w.type || ""}` === state.type)
    .filter((w) => (PRICE_BANDS[state.priceBand] || PRICE_BANDS[""])(priceOf(w)))
    .filter((w) => {
      const mine = verdictFor(scoreOf(state.ratings[ratingKey(w.id, state.me)]));
      const all = ratingsFor(w.id);
      switch (state.filter) {
        case "mine-love": return mine === "love";
        case "mine-skip": return mine === "skip";
        case "unrated": return !mine;
        case "family-love": return all.some((r) => r.verdict === "love") && !all.some((r) => r.verdict === "skip");
        default: return true;
      }
    })
    .sort(SORTS[state.sort] || SORTS.newest);
}

function timeAgo(iso) {
  if (!iso) return "never";
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(iso).toLocaleDateString();
}

// Resize the camera photo on the phone so uploads stay small.
function resizePhoto(file, maxSide = 1200) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const url = URL.createObjectURL(file);
    img.onload = () => {
      const scale = Math.min(1, maxSide / Math.max(img.width, img.height));
      const c = document.createElement("canvas");
      c.width = Math.round(img.width * scale);
      c.height = Math.round(img.height * scale);
      c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
      URL.revokeObjectURL(url);
      resolve(c.toDataURL("image/jpeg", 0.8));
    };
    img.onerror = () => { URL.revokeObjectURL(url); reject(new Error("couldn't open photo")); };
    img.src = url;
  });
}

// Crop a photo (data URL) to a box, with a little margin, so the list shows just the label.
function cropPhoto(dataUrl, box) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => {
      const padX = (box.right - box.left) * 0.04, padY = (box.bottom - box.top) * 0.04;
      const x = Math.max(0, box.left - padX), y = Math.max(0, box.top - padY);
      const w = Math.min(img.width, box.right + padX) - x, h = Math.min(img.height, box.bottom + padY) - y;
      const c = document.createElement("canvas");
      c.width = Math.round(w);
      c.height = Math.round(h);
      c.getContext("2d").drawImage(img, x, y, w, h, 0, 0, c.width, c.height);
      resolve(c.toDataURL("image/jpeg", 0.85));
    };
    img.onerror = () => reject(new Error("couldn't crop photo"));
    img.src = dataUrl;
  });
}

const photoSize = (dataUrl) => new Promise((resolve) => {
  const img = new Image();
  img.onload = () => resolve({ width: img.width, height: img.height });
  img.onerror = () => resolve({ width: 0, height: 0 });
  img.src = dataUrl;
});

// ------------------------------------------------------------ rendering
function renderPill() {
  const pill = $("#sync-pill");
  const n = pendingCount();
  pill.classList.remove("ok", "waiting", "busy");
  if (state.syncing) {
    pill.textContent = "Syncing…";
    pill.classList.add("busy");
  } else if (n > 0) {
    pill.textContent = `${n} waiting for home Wi-Fi`;
    pill.classList.add("waiting");
  } else if (state.lastSync) {
    pill.textContent = `Backed up at home · ${timeAgo(state.lastSync)}`;
    pill.classList.add("ok");
  } else {
    pill.textContent = "Not backed up yet";
    pill.classList.add("waiting");
  }
}

function familyLine(wineId) {
  const rs = ratingsFor(wineId);
  if (!rs.length) return "";
  return rs
    .sort((a, b) => (a.person === state.me ? -1 : b.person === state.me ? 1 : a.person.localeCompare(b.person)))
    .map((r) => `<span class="who v-${verdictFor(scoreOf(r))}">${esc(r.person === state.me ? "You" : r.person)}: ${scoreLabel(scoreOf(r))}</span>`)
    .join("");
}

function render() {
  renderPill();
  $("#me-name").textContent = state.me || "";
  document.querySelectorAll(".chip").forEach((c) => c.classList.toggle("on", c.dataset.filter === state.filter));
  document.querySelectorAll("#categories .tab").forEach((c) => c.classList.toggle("on", c.dataset.category === state.category));
  renderTypeFilter();
  $("#f-type").value = state.type;
  $("#f-price").value = state.priceBand;
  $("#f-sort").value = state.sort;
  const list = $("#list");
  const wines = visibleWines();
  if (!Object.values(state.wines).some((w) => !w.deleted)) {
    list.innerHTML = `<p class="empty">No bottles yet. Tap <b>Snap a bottle</b> to add your first one.</p>`;
    return;
  }
  if (!wines.length) {
    list.innerHTML = `<p class="empty">Nothing matches.</p>`;
    return;
  }
  list.innerHTML = wines.map((w) => {
    const mine = state.ratings[ratingKey(w.id, state.me)] || {};
    const photo = w.local_photo || w.photo;
    const spirit = categoryOf(w) === "spirit";
    const details = (spirit ? [w.winery, w.type, w.age, abvText(w.abv)] : [w.winery, w.year, w.type, w.grape])
      .filter(Boolean).map(esc).join(" · ");
    const price = w.price
      ? `<p class="price"><b>${esc(money(w.price))}</b>${w.price_source ? ` · ${
          w.price_url ? `<a href="${esc(w.price_url)}" target="_blank" rel="noopener noreferrer">${esc(w.price_source)}</a>` : esc(w.price_source)
        }` : ""}</p>`
      : "";
    return `
      <article class="card" data-id="${esc(w.id)}">
        <button class="thumb ${spirit ? "spirit-thumb" : ""}" data-action="open" aria-label="Edit ${esc(w.name)}">
          ${photo ? `<img src="${esc(photo)}" alt="" loading="lazy">` : `<span>${spirit ? "🥃" : "🍷"}</span>`}
        </button>
        <div class="info">
          <h3 data-action="open">${esc(w.name || (spirit ? "Unnamed spirit" : "Unnamed wine"))}</h3>
          ${details ? `<p class="details">${details}</p>` : ""}
          ${price}
          ${mine.note ? `<p class="note">“${esc(mine.note)}”</p>` : ""}
          <p class="family">${familyLine(w.id)}</p>
          <div class="scale" role="group" aria-label="Your score">${scaleHtml(scoreOf(mine), "rate")}</div>
        </div>
      </article>`;
  }).join("");
}

// The Type filter lists the types of the category shown; with both shown, grouped.
// Values are "category:type", so "Other" wine and "Other" spirit stay apart.
function renderTypeFilter() {
  const sel = $("#f-type");
  const cats = state.category ? [state.category] : ["wine", "spirit"];
  const key = cats.join();
  if (sel.dataset.cats === key) return;
  sel.dataset.cats = key;
  const opts = (c) => TYPES[c].map((t) => `<option value="${esc(`${c}:${t}`)}">${esc(t)}</option>`).join("");
  sel.innerHTML = `<option value="">Any</option>` + (cats.length === 1
    ? opts(cats[0])
    : `<optgroup label="Wine">${opts("wine")}</optgroup><optgroup label="Spirits">${opts("spirit")}</optgroup>`);
  if (state.type && !state.type.startsWith(cats.length === 1 ? `${cats[0]}:` : "")) state.type = "";
}

// ------------------------------------------------------------ the wine sheet
// Show the fields that fit a wine or a spirit, and that category's types.
function setSheetCategory(category) {
  const f = $("#wine-form");
  category = category === "spirit" ? "spirit" : "wine";
  f.dataset.category = category;
  f.querySelector(`input[name="category"][value="${category}"]`).checked = true;
  const keep = f.elements.type.value;
  f.elements.type.innerHTML = `<option value=""></option>` + TYPES[category].map((t) => `<option>${esc(t)}</option>`).join("");
  f.elements.type.value = TYPES[category].includes(keep) ? keep : "";
  $("#maker-label").textContent = category === "spirit" ? "Distillery" : "Winery";
  f.elements.note.placeholder = category === "spirit" ? "smoky, great neat, better with ice…" : "too dry, great with steak…";
}

function setSheetScore(score) {
  const f = $("#wine-form");
  f.dataset.score = String(score || 0);
  $("#sheet-scale").innerHTML = scaleHtml(score, "pick");
  $("#sheet-score-label").textContent = score ? scoreLabel(score) : "Tap a number: 1-4 not for me, 5-7 it's fine, 8-10 loved it";
}

let sheetPhoto = null;
let sheetPrice = null; // {price_source, price_url, price_checked_at} from the last lookup in this sheet

function openSheet(wine, photoData) {
  sheetPhoto = photoData || null;
  sheetPrice = wine?.price
    ? { price: wine.price, price_source: wine.price_source || "", price_url: wine.price_url || "", price_checked_at: wine.price_checked_at || "" }
    : null;
  const f = $("#wine-form");
  f.reset();
  f.elements.id.value = wine?.id || "";
  const category = wine ? categoryOf(wine) : state.category || "wine";
  delete f.dataset.picked;
  f.elements.type.innerHTML = "";
  setSheetCategory(category);
  for (const k of WINE_FIELDS) if (k !== "type") f.elements[k].value = wine?.[k] || "";
  if (wine?.type && !TYPES[category].includes(wine.type)) f.elements.type.add(new Option(wine.type));
  f.elements.type.value = wine?.type || "";
  f.elements.price.value = wine?.price || "";
  renderPriceSource();
  $("#price-btn").hidden = !state.priceLookup;
  const mine = wine ? state.ratings[ratingKey(wine.id, state.me)] || {} : {};
  f.elements.note.value = mine.note || "";
  setSheetScore(scoreOf(mine));
  const photo = photoData || wine?.local_photo || wine?.photo;
  $("#sheet-photo").innerHTML = photo ? `<img src="${esc(photo)}" alt="">` : "";
  $("#delete-btn").hidden = !wine;
  $("#sheet-title").textContent = wine ? (category === "spirit" ? "Edit spirit" : "Edit wine") : "New bottle";
  $("#label-status").textContent = "";
  $("#sheet").showModal();
}

function renderPriceSource() {
  const el = $("#price-source");
  const p = sheetPrice;
  if (!p || !p.price_source) { el.textContent = ""; return; }
  const when = p.price_checked_at ? ` · checked ${new Date(p.price_checked_at).toLocaleDateString()}` : "";
  el.innerHTML = p.price_url
    ? `From <a href="${esc(p.price_url)}" target="_blank" rel="noopener noreferrer">${esc(p.price_source)}</a>${esc(when)}`
    : `From ${esc(p.price_source)}${esc(when)}`;
}

async function findPrice({ quiet = false } = {}) {
  if (!state.priceLookup) return;
  const f = $("#wine-form");
  const wine = { category: f.dataset.category };
  for (const k of WINE_FIELDS) wine[k] = f.elements[k].value.trim();
  const el = $("#price-source");
  if (!wine.name && !wine.winery) {
    if (!quiet) el.textContent = "Fill in the name first.";
    return;
  }
  const btn = $("#price-btn");
  btn.disabled = true;
  el.textContent = "Checking Total Wine…";
  try {
    const res = await fetch("/api/price", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(wine),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "failed");
    if (!data.price) {
      el.textContent = "Couldn't find a price online. You can type what you paid.";
      return;
    }
    f.elements.price.value = data.price;
    sheetPrice = data;
    renderPriceSource();
  } catch (e) {
    el.textContent = !state.online
      ? "Can't look up prices away from home. Type what you paid."
      : "Couldn't look up a price. Type what you paid.";
  } finally {
    btn.disabled = false;
  }
}

async function readLabel(photoData) {
  if (!state.labelReading) return;
  const status = $("#label-status");
  status.textContent = "Reading the label…";
  try {
    const { width, height } = await photoSize(photoData);
    const res = await fetch("/api/label", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ image: photoData, width, height }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "failed");
    const f = $("#wine-form");
    // The label says whether it's a wine or a spirit, unless someone picked one by hand already.
    if (data.category && !f.dataset.picked) setSheetCategory(data.category);
    const fill = data.category && data.category !== f.dataset.category ? ["name"] : WINE_FIELDS;
    for (const k of fill) if (data[k] && !f.elements[k].value) f.elements[k].value = data[k];
    status.textContent = "Filled in from the label. Check it looks right.";
    // Use just the label as the bottle's picture, so every bottle in the list looks alike.
    if (data.label_box && sheetPhoto === photoData) {
      try {
        const cropped = await cropPhoto(photoData, data.label_box);
        if (sheetPhoto === photoData) {
          sheetPhoto = cropped;
          $("#sheet-photo").innerHTML = `<img src="${esc(cropped)}" alt="">`;
        }
      } catch (_) { /* keep the whole photo */ }
    }
    if (!f.elements.price.value) findPrice({ quiet: true });
  } catch (e) {
    status.textContent = navigator.onLine === false || !state.online
      ? "Can't read the label away from home. Type the name in."
      : "Couldn't read the label. Type the name in.";
  }
}

// ------------------------------------------------------------ name picker
function askName() {
  const dlg = $("#who");
  $("#people").innerHTML = state.people
    .map((p) => `<button type="button" class="person" data-name="${esc(p)}">${esc(p)}</button>`)
    .join("");
  $("#who-form").reset();
  dlg.showModal();
}

async function setMe(name) {
  name = normalizePerson(name);
  if (!name) return;
  state.me = name;
  await db.set("me", name);
  if (!state.people.includes(name)) state.people = [...state.people, name].sort();
  $("#who").close();
  render();
  sync();
}

// ------------------------------------------------------------ wiring
function wire() {
  $("#snap").addEventListener("click", () => $("#camera").click());
  $("#camera").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file) return;
    let data = null;
    try {
      data = await resizePhoto(file);
    } catch (_) { /* unreadable photo: still let them type the bottle in */ }
    openSheet(null, data);
    if (data) readLabel(data);
    else $("#label-status").textContent = "Couldn't open that photo. Type the name in.";
  });
  $("#manual").addEventListener("click", () => openSheet(null, null));

  $("#search").addEventListener("input", (e) => { state.query = e.target.value; render(); });
  $("#f-type").addEventListener("change", (e) => { state.type = e.target.value; render(); });
  $("#categories").addEventListener("click", (e) => {
    const tab = e.target.closest(".tab");
    if (!tab) return;
    state.category = tab.dataset.category;
    db.set("category", state.category);
    render();
  });
  $("#wine-form").addEventListener("change", (e) => {
    if (e.target.name !== "category") return;
    $("#wine-form").dataset.picked = "1";
    setSheetCategory(e.target.value);
  });
  $("#f-price").addEventListener("change", (e) => { state.priceBand = e.target.value; render(); });
  $("#f-sort").addEventListener("change", (e) => { state.sort = e.target.value; db.set("sort", state.sort); render(); });
  $("#price-btn").addEventListener("click", () => findPrice());
  $("#filters").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    state.filter = chip.dataset.filter;
    render();
  });

  $("#list").addEventListener("click", async (e) => {
    const card = e.target.closest(".card");
    const btn = e.target.closest("[data-action]");
    if (!card || !btn) return;
    const id = card.dataset.id;
    if (btn.dataset.action === "open") openSheet(state.wines[id]);
    if (btn.dataset.action === "rate") {
      const cur = scoreOf(state.ratings[ratingKey(id, state.me)]);
      const picked = Number(btn.dataset.score);
      await rate(id, cur === picked ? 0 : picked); // tapping your score again clears it
      render();
      sync();
    }
  });

  $("#sheet-scale").addEventListener("click", (e) => {
    const b = e.target.closest("[data-score]");
    if (!b) return;
    const picked = Number(b.dataset.score);
    setSheetScore(Number($("#wine-form").dataset.score) === picked ? 0 : picked);
  });
  $("#wine-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (e.submitter?.value === "cancel") return $("#sheet").close();
    const f = e.target;
    const fields = { category: f.dataset.category };
    for (const k of WINE_FIELDS) fields[k] = f.elements[k].value.trim();
    const typedAbv = fields.abv;
    fields.abv = cleanAbv(typedAbv);
    if (typedAbv && !fields.abv) {
      $("#label-status").textContent = "ABV should be a percent like 45, or proof like 90 proof.";
      return;
    }
    const typed = f.elements.price.value.trim().replace(/[$,]/g, "");
    const price = /^\d{1,5}(\.\d{1,2})?$/.test(typed) ? Number(typed).toFixed(2) : "";
    if (typed && !price) {
      $("#label-status").textContent = "Price should be a number, like 18.99.";
      return;
    }
    fields.price = price;
    if (!price) {
      Object.assign(fields, { price_source: "", price_url: "", price_checked_at: "" });
    } else if (sheetPrice && sheetPrice.price === price) {
      Object.assign(fields, { price_source: sheetPrice.price_source, price_url: sheetPrice.price_url, price_checked_at: sheetPrice.price_checked_at });
    } else {
      // Typed in by hand: it's what this person paid.
      Object.assign(fields, { price_source: `${state.me} paid`, price_url: "", price_checked_at: nowIso() });
    }
    if (!fields.name && !fields.winery) {
      $("#label-status").textContent = `Give it a name (or at least the ${fields.category === "spirit" ? "distillery" : "winery"}).`;
      return;
    }
    if (f.elements.id.value) fields.id = f.elements.id.value;
    const wine = await saveWine(fields, sheetPhoto);
    const mine = state.ratings[ratingKey(wine.id, state.me)] || {};
    const score = Number(f.dataset.score) || 0;
    if (score !== scoreOf(mine) || f.elements.note.value.trim() !== (mine.note || "")) {
      await rate(wine.id, score, f.elements.note.value.trim());
    }
    $("#sheet").close();
    render();
    sync();
  });
  $("#delete-btn").addEventListener("click", async () => {
    const id = $("#wine-form").elements.id.value;
    if (id && confirm("Remove this bottle for everyone?")) {
      await deleteWine(id);
      $("#sheet").close();
      render();
      sync();
    }
  });

  $("#who-form").addEventListener("submit", (e) => {
    e.preventDefault();
    setMe(e.target.elements.name.value);
  });
  $("#people").addEventListener("click", (e) => {
    const b = e.target.closest(".person");
    if (b) setMe(b.dataset.name);
  });
  $("#me").addEventListener("click", askName);
  $("#sync-pill").addEventListener("click", sync);

  // Sync when the app opens, when you come back to it, when the network returns, and every 30s.
  document.addEventListener("visibilitychange", () => { if (!document.hidden) sync(); });
  window.addEventListener("online", sync);
  window.addEventListener("focus", sync);
  setInterval(() => { if (!document.hidden) sync(); }, SYNC_EVERY_MS);
  setInterval(renderPill, 60000);
}

async function start() {
  await load();
  state.labelReading = await db.get("labelReading", false);
  state.priceLookup = await db.get("priceLookup", false);
  state.sort = await db.get("sort", "newest");
  state.category = await db.get("category", "");
  wire();
  render();
  if ("serviceWorker" in navigator && window.isSecureContext) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
  await refreshConfig();
  if (!state.me) askName();
  else sync();
}

start();
