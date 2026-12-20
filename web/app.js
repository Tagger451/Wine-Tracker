// Family wine & spirits list: an online-only phone app on Supabase.
// The list lives in Supabase (Postgres + a private photo bucket). Label reading
// and price lookup go through the "claude" Edge Function. Nothing is kept on
// the phone except the sign-in, so with no signal it says so and you try again.

const VERDICTS = {
  love: { label: "Loved it" },
  fine: { label: "It's fine" },
  skip: { label: "Not for me" },
};
// A rating is a score from 1 to 10, grouped into three verdicts for the filters.
const verdictFor = (score) => (score >= 8 ? "love" : score >= 5 ? "fine" : score >= 1 ? "skip" : "");
const scoreOf = (r) => Number(r?.score) || 0;
// Wines and spirits share the same fields: for a spirit, "winery" is the distillery
// and "type" is the spirit type. Age and ABV are only shown for spirits.
const WINE_FIELDS = ["name", "winery", "year", "type", "grape", "age", "abv"];
const TYPES = {
  wine: ["Red", "White", "Rosé", "Sparkling", "Dessert", "Other"],
  spirit: ["Bourbon", "Rye", "Scotch", "Irish Whiskey", "Japanese Whisky", "Other Whiskey",
           "Tequila", "Mezcal", "Gin", "Vodka", "Rum", "Brandy", "Cognac", "Liqueur", "Other"],
};
const categoryOf = (w) => (w?.category === "spirit" ? "spirit" : "wine");
// "45", "45%", "90 proof" -> "45"; anything else -> "" (same rule as the database)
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
const PHOTO_BUCKET = "labels";
const PHOTO_URL_SECONDS = 12 * 3600;
const REFRESH_AFTER_MS = 30000;

const cfg = window.WINE_CONFIG || {};
const sb = cfg.supabaseUrl && cfg.supabaseKey
  ? supabase.createClient(cfg.supabaseUrl, cfg.supabaseKey, {
      auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: false },
    })
  : null;

const state = {
  me: "",
  email: "",
  wines: {},      // id -> bottle
  ratings: {},    // "bottleId|person" -> rating
  photoUrls: {},  // storage path -> signed URL (or a data URL just taken)
  claudeOn: false,
  loadedAt: 0,
  loading: false,
  online: true,
  filter: "all",
  query: "",
  category: localStorage.getItem("category") || "",
  type: "",
  priceBand: "",
  sort: localStorage.getItem("sort") || "newest",
};

const ratingKey = (wineId, person) => `${wineId}|${person}`;
const newId = () =>
  (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2));

// ------------------------------------------------------------ connection trouble
const NO_CONNECTION = "No connection. Check your signal and try again.";

function looksOffline(err) {
  if (navigator.onLine === false) return true;
  const msg = String(err?.message || err || "");
  return err?.name === "TypeError" || err?.name === "FunctionsFetchError" || err?.name === "StorageUnknownError" ||
    /failed to fetch|networkerror|load failed|network request failed|fetch failed/i.test(msg);
}

// A plain sentence for anything that went wrong talking to Supabase.
function problem(err, what = "That didn't work") {
  if (looksOffline(err)) return NO_CONNECTION;
  const msg = String(err?.message || err || "").slice(0, 160);
  return msg ? `${what}: ${msg}. Try again.` : `${what}. Try again.`;
}

// supabase-js returns {data, error} instead of throwing; this turns errors into throws.
async function must(promise) {
  const { data, error } = await promise;
  if (error) throw error;
  return data;
}

function showBanner(text) {
  $("#banner-text").textContent = text;
  $("#banner").hidden = !text;
}

// ------------------------------------------------------------ helpers
const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function ratingsFor(wineId) {
  return Object.values(state.ratings).filter((r) => r.bottle_id === wineId && scoreOf(r));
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
    .filter((w) => !q || [w.name, w.winery, w.grape, w.type, w.year, w.age, w.added_by].join(" ").toLowerCase().includes(q))
    .filter((w) => !state.category || categoryOf(w) === state.category)
    .filter((w) => !state.type || `${categoryOf(w)}:${w.type || ""}` === state.type)
    .filter((w) => (PRICE_BANDS[state.priceBand] || PRICE_BANDS[""])(priceOf(w)))
    .filter((w) => {
      const mine = verdictFor(scoreOf(state.ratings[ratingKey(w.id, state.me)]));
      const all = ratingsFor(w.id).map((r) => verdictFor(scoreOf(r)));
      switch (state.filter) {
        case "mine-love": return mine === "love";
        case "mine-skip": return mine === "skip";
        case "unrated": return !mine;
        case "family-love": return all.includes("love") && !all.includes("skip");
        default: return true;
      }
    })
    .sort(SORTS[state.sort] || SORTS.newest);
}

function timeAgo(ms) {
  if (!ms) return "never";
  const s = (Date.now() - ms) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(ms).toLocaleDateString();
}

// Redraw the photo on the phone: it shrinks the upload, and because only the
// pixels are copied, the camera's hidden details (EXIF: GPS location, time,
// phone model) are never uploaded.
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

const dataUrlToBlob = async (dataUrl) => (await fetch(dataUrl)).blob();

// ------------------------------------------------------------ talking to Supabase
async function loadAll({ quiet = false } = {}) {
  if (state.loading) return;
  state.loading = true;
  renderPill();
  try {
    const [bottles, ratings] = await Promise.all([
      must(sb.from("bottles").select("*")),
      must(sb.from("ratings").select("*")),
    ]);
    state.wines = Object.fromEntries(bottles.map((w) => [w.id, w]));
    state.ratings = Object.fromEntries(ratings.map((r) => [ratingKey(r.bottle_id, r.person), r]));
    await signPhotos(bottles.map((w) => w.photo).filter((p) => p && !state.photoUrls[p]?.startsWith("data:")));
    state.loadedAt = Date.now();
    state.online = true;
    showBanner("");
  } catch (e) {
    state.online = !looksOffline(e);
    if (!quiet || !state.online) showBanner(problem(e, "Couldn't load the list"));
  } finally {
    state.loading = false;
    render();
  }
}

// Label photos are private: the app gets short-lived links to show them.
async function signPhotos(paths) {
  if (!paths.length) return;
  const signed = await must(sb.storage.from(PHOTO_BUCKET).createSignedUrls(paths, PHOTO_URL_SECONDS));
  for (const s of signed) if (s.signedUrl) state.photoUrls[s.path] = s.signedUrl;
}

// Calls the Edge Function; returns its JSON, or throws with its error message.
async function callClaude(body) {
  const { data, error } = await sb.functions.invoke("claude", { body });
  if (!error) return data;
  let message = error.message;
  try {
    const j = await error.context.json();
    if (j?.error) message = j.error;
  } catch (_) { /* not JSON */ }
  const e = new Error(message);
  e.name = error.name;
  e.status = error.context?.status;
  throw e;
}

async function checkClaude() {
  try {
    state.claudeOn = !!(await callClaude({ action: "status" })).enabled;
  } catch (_) {
    state.claudeOn = false;
  }
  $("#price-btn").hidden = !state.claudeOn;
}

// Save the bottle (and its label photo, if there's a new one).
async function saveWine(fields, photoData) {
  const id = fields.id || newId();
  const existing = state.wines[id];
  const row = { ...fields, id };
  if (photoData) {
    const path = `${id}.jpg`;
    await must(sb.storage.from(PHOTO_BUCKET).upload(path, await dataUrlToBlob(photoData),
      { contentType: "image/jpeg", upsert: true }));
    row.photo = path;
  }
  const saved = await must(existing
    ? sb.from("bottles").update(row).eq("id", id).select().single()
    : sb.from("bottles").insert(row).select().single());
  state.wines[id] = saved;
  if (photoData) state.photoUrls[saved.photo] = photoData; // show it without a round trip
  return saved;
}

async function deleteWine(id) {
  const w = state.wines[id];
  await must(sb.from("bottles").delete().eq("id", id));
  if (w?.photo) sb.storage.from(PHOTO_BUCKET).remove([w.photo]); // best effort
  delete state.wines[id];
  for (const k of Object.keys(state.ratings)) if (k.startsWith(`${id}|`)) delete state.ratings[k];
}

// Your score and note. A score of 0 with no note removes your rating.
async function rate(wineId, score, note) {
  const key = ratingKey(wineId, state.me);
  if (!score && !note) {
    await must(sb.from("ratings").delete().eq("bottle_id", wineId).eq("person", state.me));
    delete state.ratings[key];
    return;
  }
  state.ratings[key] = await must(sb.from("ratings")
    .upsert({ bottle_id: wineId, person: state.me, score, note }, { onConflict: "bottle_id,person" })
    .select().single());
}

// ------------------------------------------------------------ rendering
function renderPill() {
  const pill = $("#sync-pill");
  pill.classList.remove("ok", "waiting", "busy");
  if (state.loading) {
    pill.textContent = "Updating…";
    pill.classList.add("busy");
  } else if (!state.online) {
    pill.textContent = "No connection · tap to try again";
    pill.classList.add("waiting");
  } else {
    pill.textContent = `Up to date · ${timeAgo(state.loadedAt)}`;
    pill.classList.add("ok");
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
  if (!Object.keys(state.wines).length) {
    list.innerHTML = state.loadedAt
      ? `<p class="empty">No bottles yet. Tap <b>Snap a bottle</b> to add your first one.</p>`
      : `<p class="empty">${state.loading ? "Loading the list…" : "The list isn't loaded yet."}</p>`;
    return;
  }
  if (!wines.length) {
    list.innerHTML = `<p class="empty">Nothing matches.</p>`;
    return;
  }
  list.innerHTML = wines.map((w) => {
    const mine = state.ratings[ratingKey(w.id, state.me)] || {};
    const photo = w.photo && state.photoUrls[w.photo];
    const spirit = categoryOf(w) === "spirit";
    const details = (spirit ? [w.winery, w.type, w.age, abvText(w.abv)] : [w.winery, w.year, w.type, w.grape])
      .filter(Boolean).map(esc).join(" · ");
    const safeUrl = /^https?:\/\//.test(w.price_url || "") ? w.price_url : "";
    const price = w.price
      ? `<p class="price"><b>${esc(money(w.price))}</b>${w.price_source ? ` · ${
          safeUrl ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${esc(w.price_source)}</a>` : esc(w.price_source)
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

// ------------------------------------------------------------ CSV export
const csvCell = (v) => {
  const s = String(v ?? "");
  // A leading = + - @ would run as a formula in a spreadsheet: quote it as text.
  const safe = /^[=+\-@\t\r]/.test(s) ? `'${s}` : s;
  return /[",\n\r]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe;
};

function exportCsv() {
  const head = ["category", "name", "winery_or_distillery", "year", "type", "grape", "age", "abv", "price",
    "price_from", "price_link", "added_by", "added_at", "person", "score", "verdict", "note", "rated_at"];
  const rows = [head];
  const wines = Object.values(state.wines).sort((a, b) => (a.name || "").localeCompare(b.name || ""));
  for (const w of wines) {
    const base = [categoryOf(w) === "spirit" ? "Spirit" : "Wine", w.name, w.winery, w.year, w.type, w.grape,
      w.age, w.abv, w.price, w.price_source, w.price_url, w.added_by, w.created_at];
    const rs = Object.values(state.ratings).filter((r) => r.bottle_id === w.id)
      .sort((a, b) => a.person.localeCompare(b.person));
    if (!rs.length) rows.push([...base, "", "", "", "", ""]);
    for (const r of rs) {
      const v = verdictFor(scoreOf(r));
      rows.push([...base, r.person, scoreOf(r) || "", v ? VERDICTS[v].label : "", r.note, r.updated_at]);
    }
  }
  const blob = new Blob([rows.map((r) => r.map(csvCell).join(",")).join("\r\n") + "\r\n"], { type: "text/csv" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `wine-list-${new Date().toISOString().slice(0, 10)}.csv`;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}

// ------------------------------------------------------------ the bottle sheet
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

let sheetPhoto = null;   // a new photo (data URL) to upload on save
let sheetPrice = null;   // {price, price_source, price_url, price_checked_at} from the last lookup in this sheet
let photoQueue = [];     // photos picked from the library, waiting their turn
let queueTotal = 0;

function openSheet(wine, photoData) {
  labelJob++; // a label still being read belongs to the previous bottle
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
  $("#price-btn").hidden = !state.claudeOn;
  const mine = wine ? state.ratings[ratingKey(wine.id, state.me)] || {} : {};
  f.elements.note.value = mine.note || "";
  setSheetScore(scoreOf(mine));
  const photo = photoData || (wine?.photo && state.photoUrls[wine.photo]);
  $("#sheet-photo").innerHTML = photo ? `<img src="${esc(photo)}" alt="">` : "";
  $("#delete-btn").hidden = !wine;
  const of = queueTotal > 1 ? ` (${queueTotal - photoQueue.length} of ${queueTotal})` : "";
  $("#sheet-title").textContent = (wine ? (category === "spirit" ? "Edit spirit" : "Edit wine") : "New bottle") + of;
  $("#label-status").textContent = "";
  $("#save-status").textContent = "";
  $("#save-btn").disabled = false;
  if (!$("#sheet").open) $("#sheet").showModal();
}

function renderPriceSource() {
  const el = $("#price-source");
  const p = sheetPrice;
  if (!p || !p.price_source) { el.textContent = ""; return; }
  const when = p.price_checked_at ? ` · checked ${new Date(p.price_checked_at).toLocaleDateString()}` : "";
  const safeUrl = /^https?:\/\//.test(p.price_url || "") ? p.price_url : "";
  el.innerHTML = safeUrl
    ? `From <a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${esc(p.price_source)}</a>${esc(when)}`
    : `From ${esc(p.price_source)}${esc(when)}`;
}

// Total Wine first; if it isn't sold there, another well-known store.
async function findPrice({ quiet = false } = {}) {
  if (!state.claudeOn) return;
  const f = $("#wine-form");
  const sheetId = f.elements.id.value;
  const bottle = { category: f.dataset.category };
  for (const k of WINE_FIELDS) bottle[k] = f.elements[k].value.trim();
  const el = $("#price-source");
  if (!bottle.name && !bottle.winery) {
    if (!quiet) el.textContent = "Fill in the name first.";
    return;
  }
  const btn = $("#price-btn");
  btn.disabled = true;
  const stillHere = () => $("#sheet").open && f.elements.id.value === sheetId;
  try {
    el.textContent = "Checking Total Wine…";
    let data = await callClaude({ action: "price", where: "totalwine", bottle });
    if (!data.price && stillHere()) {
      el.textContent = "Not at Total Wine. Checking other stores…";
      data = await callClaude({ action: "price", where: "anywhere", bottle });
    }
    if (!stillHere()) return;
    if (!data.price) {
      el.textContent = "Couldn't find a price online. You can type what you paid.";
      return;
    }
    if (!f.elements.price.value || !quiet) f.elements.price.value = data.price;
    sheetPrice = data;
    renderPriceSource();
  } catch (e) {
    if (stillHere()) el.textContent = looksOffline(e) ? `${NO_CONNECTION} Or type what you paid.` : "Couldn't look up a price. Type what you paid.";
  } finally {
    btn.disabled = false;
  }
}

let labelJob = 0;

async function readLabel(photoData) {
  const job = ++labelJob;
  const current = () => job === labelJob && $("#sheet").open && sheetPhoto === photoData;
  const status = $("#label-status");
  if (!state.claudeOn) {
    status.textContent = "Type the name in. (Label reading isn't set up.)";
    return;
  }
  status.textContent = "Reading the label…";
  try {
    const { width, height } = await photoSize(photoData);
    const data = await callClaude({ action: "label", image: photoData, width, height });
    if (!current()) return; // saved already, or moved on to another bottle
    const f = $("#wine-form");
    // The label says whether it's a wine or a spirit, unless someone picked one by hand already.
    if (data.category && !f.dataset.picked) setSheetCategory(data.category);
    const fill = data.category && data.category !== f.dataset.category ? ["name"] : WINE_FIELDS;
    for (const k of fill) if (data[k] && !f.elements[k].value) f.elements[k].value = data[k];
    status.textContent = "Filled in from the label. Check it looks right.";
    // Use just the label as the bottle's picture, so every bottle in the list looks alike.
    if (data.label_box) {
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
    if (!current()) return;
    status.textContent = looksOffline(e)
      ? `${NO_CONNECTION} Or type the name in.`
      : "Couldn't read the label. Type the name in.";
  }
}

async function startPhoto(file) {
  let data = null;
  try {
    data = await resizePhoto(file);
  } catch (_) { /* unreadable photo: still let them type the bottle in */ }
  openSheet(null, data);
  if (data) readLabel(data);
  else $("#label-status").textContent = "Couldn't open that photo. Type the name in.";
}

// After one sheet closes, the next photo picked from the library opens.
function nextQueuedPhoto() {
  if (photoQueue.length) startPhoto(photoQueue.shift());
  else queueTotal = 0;
}

// ------------------------------------------------------------ signing in
function showScreen(name) {
  for (const id of ["signin", "not-family", "setup", "app"]) $(`#${id}`).hidden = id !== name;
  $("#me").hidden = $("#sync-pill").hidden = name !== "app";
}

function showSignIn() {
  showScreen("signin");
  $("#email-form").hidden = false;
  $("#code-form").hidden = true;
  $("#signin-status").textContent = "";
}

async function afterSignIn(session) {
  state.email = session.user.email || "";
  let name = null;
  try {
    name = await must(sb.rpc("my_name"));
  } catch (e) {
    showScreen("signin");
    $("#signin-status").textContent = problem(e, "Couldn't check the family list");
    $("#email-form").hidden = true;
    return;
  }
  if (!name) {
    $("#nf-email").textContent = state.email;
    showScreen("not-family");
    return;
  }
  state.me = name;
  showScreen("app");
  render();
  checkClaude();
  await loadAll();
}

// ------------------------------------------------------------ wiring
function wire() {
  $("#banner-close").addEventListener("click", () => showBanner(""));

  $("#email-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const email = e.target.elements.email.value.trim().toLowerCase();
    const btn = e.target.querySelector("button");
    btn.disabled = true;
    $("#signin-status").textContent = "Sending…";
    try {
      await must(sb.auth.signInWithOtp({ email, options: { shouldCreateUser: true } }));
      $("#code-email").textContent = email;
      $("#email-form").hidden = true;
      $("#code-form").hidden = false;
      $("#code-form").elements.code.value = "";
      $("#code-form").elements.code.focus();
      $("#signin-status").textContent = "";
    } catch (err) {
      $("#signin-status").textContent = /family list|not allowed|signups/i.test(err.message || "")
        ? "That email isn't on the family list."
        : problem(err, "Couldn't send a code");
    } finally {
      btn.disabled = false;
    }
  });
  $("#code-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const email = $("#code-email").textContent;
    const token = e.target.elements.code.value.trim();
    const btn = e.target.querySelector("button");
    btn.disabled = true;
    $("#signin-status").textContent = "Checking…";
    try {
      const data = await must(sb.auth.verifyOtp({ email, token, type: "email" }));
      $("#signin-status").textContent = "";
      await afterSignIn(data.session);
    } catch (err) {
      $("#signin-status").textContent = looksOffline(err) ? NO_CONNECTION : "That code didn't work. Check it, or send a new one.";
    } finally {
      btn.disabled = false;
    }
  });
  $("#code-back").addEventListener("click", showSignIn);
  const signOut = async () => {
    try { await sb.auth.signOut(); } catch (_) { /* signed out on this phone anyway */ }
    state.me = "";
    state.wines = {};
    state.ratings = {};
    $("#account").close();
    showSignIn();
  };
  $("#nf-signout").addEventListener("click", signOut);
  $("#signout").addEventListener("click", signOut);
  $("#me").addEventListener("click", () => {
    $("#acct-name").textContent = state.me;
    $("#acct-email").textContent = state.email;
    $("#account").showModal();
  });

  $("#snap").addEventListener("click", () => $("#camera").click());
  $("#from-photos").addEventListener("click", () => $("#library").click());
  $("#camera").addEventListener("change", (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (file) startPhoto(file);
  });
  $("#library").addEventListener("change", (e) => {
    const files = [...e.target.files];
    e.target.value = "";
    if (!files.length) return;
    photoQueue = files;
    queueTotal = files.length;
    nextQueuedPhoto();
  });
  $("#manual").addEventListener("click", () => openSheet(null, null));
  $("#sheet").addEventListener("close", () => setTimeout(nextQueuedPhoto, 0));

  $("#search").addEventListener("input", (e) => { state.query = e.target.value; render(); });
  $("#f-type").addEventListener("change", (e) => { state.type = e.target.value; render(); });
  $("#categories").addEventListener("click", (e) => {
    const tab = e.target.closest(".tab");
    if (!tab) return;
    state.category = tab.dataset.category;
    localStorage.setItem("category", state.category);
    render();
  });
  $("#wine-form").addEventListener("change", (e) => {
    if (e.target.name !== "category") return;
    $("#wine-form").dataset.picked = "1";
    setSheetCategory(e.target.value);
  });
  $("#f-price").addEventListener("change", (e) => { state.priceBand = e.target.value; render(); });
  $("#f-sort").addEventListener("change", (e) => { state.sort = e.target.value; localStorage.setItem("sort", state.sort); render(); });
  $("#price-btn").addEventListener("click", () => findPrice());
  $("#export").addEventListener("click", exportCsv);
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
      const mine = state.ratings[ratingKey(id, state.me)];
      const cur = scoreOf(mine);
      const picked = Number(btn.dataset.score);
      const before = mine ? { ...mine } : undefined;
      const score = cur === picked ? 0 : picked; // tapping your score again clears it
      // Show it right away; put it back if it couldn't be saved.
      state.ratings[ratingKey(id, state.me)] = { ...(mine || { bottle_id: id, person: state.me, note: "" }), score };
      render();
      try {
        await rate(id, score, mine?.note || "");
        state.online = true;
      } catch (err) {
        if (before) state.ratings[ratingKey(id, state.me)] = before;
        else delete state.ratings[ratingKey(id, state.me)];
        state.online = !looksOffline(err);
        showBanner(problem(err, "Your score wasn't saved"));
      }
      render();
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
    const say = (t) => { $("#save-status").textContent = t; };
    const fields = { category: f.dataset.category };
    for (const k of WINE_FIELDS) fields[k] = f.elements[k].value.trim();
    const typedAbv = fields.abv;
    fields.abv = cleanAbv(typedAbv);
    if (typedAbv && !fields.abv) return say("ABV should be a percent like 45, or proof like 90 proof.");
    const typed = f.elements.price.value.trim().replace(/[$,]/g, "");
    const price = /^\d{1,5}(\.\d{1,2})?$/.test(typed) ? Number(typed).toFixed(2) : "";
    if (typed && !price) return say("Price should be a number, like 18.99.");
    fields.price = price;
    if (!price) {
      Object.assign(fields, { price_source: "", price_url: "", price_checked_at: null });
    } else if (sheetPrice && sheetPrice.price === price) {
      Object.assign(fields, { price_source: sheetPrice.price_source, price_url: sheetPrice.price_url, price_checked_at: sheetPrice.price_checked_at || null });
    } else {
      // Typed in by hand: it's what this person paid.
      Object.assign(fields, { price_source: `${state.me} paid`, price_url: "", price_checked_at: new Date().toISOString() });
    }
    if (!fields.name && !fields.winery) {
      return say(`Give it a name (or at least the ${fields.category === "spirit" ? "distillery" : "winery"}).`);
    }
    if (f.elements.id.value) fields.id = f.elements.id.value;
    const btn = $("#save-btn");
    btn.disabled = true;
    say("Saving…");
    try {
      const wine = await saveWine(fields, sheetPhoto);
      f.elements.id.value = wine.id; // a retry updates this bottle instead of adding another
      sheetPhoto = null;
      const mine = state.ratings[ratingKey(wine.id, state.me)] || {};
      const score = Number(f.dataset.score) || 0;
      const note = f.elements.note.value.trim();
      if (score !== scoreOf(mine) || note !== (mine.note || "")) await rate(wine.id, score, note);
      state.online = true;
      $("#sheet").close();
      render();
    } catch (err) {
      // Keep everything they typed so they can just tap Save again.
      state.online = !looksOffline(err);
      say(problem(err, "Not saved"));
      renderPill();
    } finally {
      btn.disabled = false;
    }
  });
  $("#delete-btn").addEventListener("click", async () => {
    const id = $("#wine-form").elements.id.value;
    if (!id || !confirm("Remove this bottle for everyone?")) return;
    try {
      await deleteWine(id);
      $("#sheet").close();
      render();
    } catch (err) {
      $("#save-status").textContent = problem(err, "Not removed");
    }
  });

  $("#sync-pill").addEventListener("click", () => loadAll());
  // Fresh list when you come back to the app, or when the signal returns.
  const refresh = () => {
    if (state.me && !document.hidden && Date.now() - state.loadedAt > REFRESH_AFTER_MS) loadAll({ quiet: true });
  };
  document.addEventListener("visibilitychange", refresh);
  window.addEventListener("online", () => { state.online = true; refresh(); });
  window.addEventListener("offline", () => { state.online = false; renderPill(); });
  setInterval(renderPill, 60000);
}

async function start() {
  if (!sb) return showScreen("setup");
  wire();
  const { data } = await sb.auth.getSession();
  if (data.session) await afterSignIn(data.session);
  else showSignIn();
  sb.auth.onAuthStateChange((event) => {
    if (event === "SIGNED_OUT" && state.me) {
      state.me = "";
      showSignIn();
    }
  });
}

start();
