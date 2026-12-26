// End-to-end test of the whole app against a local Supabase (`supabase start`),
// in a phone-sized browser. It signs in by email code, adds bottles by hand and
// from photos, reads labels and looks up prices (with a fake Claude), goes
// offline, rates as two family members and exports CSV.
//
//   npx supabase start            # from the repo root
//   node --test tests/e2e.test.mjs
//
// The Edge Function must be able to reach the fake Claude on this machine:
// give it ANTHROPIC_API_KEY=test-key and
// ANTHROPIC_BASE_URL=http://host.docker.internal:8765 (supabase/functions/.env).
// It wipes the local database's bottles, ratings and family tables.

import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { execSync } from "node:child_process";
import { createRequire } from "node:module";

// require() so a globally installed Playwright (NODE_PATH) works too
const { chromium, devices } = createRequire(import.meta.url)("playwright");

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const status = (() => {
  if (process.env.SUPABASE_URL) {
    return { API_URL: process.env.SUPABASE_URL, PUBLISHABLE_KEY: process.env.SUPABASE_PUBLISHABLE_KEY,
      SECRET_KEY: process.env.SUPABASE_SECRET_KEY, MAILPIT_URL: process.env.MAILPIT_URL || "http://127.0.0.1:54324" };
  }
  return JSON.parse(execSync("npx supabase status -o json", { cwd: ROOT }).toString());
})();
const API = status.API_URL;
const PUB = status.PUBLISHABLE_KEY;
const SECRET = status.SECRET_KEY;
const MAILPIT = status.MAILPIT_URL || "http://127.0.0.1:54324";
const SHOTS = process.env.SHOTS_DIR || path.join(os.tmpdir(), "wine-shots");
fs.mkdirSync(SHOTS, { recursive: true });

// ------------------------------------------------------------ helpers
async function rest(method, p, body, key = SECRET, extra = {}) {
  const res = await fetch(`${API}${p}`, {
    method,
    headers: { apikey: key, "Content-Type": "application/json", Prefer: "return=representation", ...extra },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await res.text();
  return { status: res.status, body: text ? JSON.parse(text) : null };
}

async function latestCode(email, after, tries = 40) {
  email = email.toLowerCase(); // the app sends codes to the lower-case address
  let last = "";
  for (let i = 0; i < tries; i++) {
    const list = await (await fetch(`${MAILPIT}/api/v1/messages?limit=50`)).json();
    const m = (list.messages || []).find((x) => new Date(x.Created).getTime() >= after - 2000 &&
      (x.To || []).some((t) => t.Address.toLowerCase() === email));
    if (m) {
      const full = await (await fetch(`${MAILPIT}/api/v1/message/${m.ID}`)).json();
      last = full.Text || full.HTML || "";
      const code = /\b(\d{6,10})\b/.exec(last)?.[1];
      if (code) return code;
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`no sign-in code mailed to ${email}; last email: ${last.slice(0, 300) || "(none)"}`);
}

// A JPEG with a fake EXIF block holding a "GPS" marker, to prove the app strips it.
const MARKER = "GPS-TEST-MARKER-51.5N";
function withExif(jpeg) {
  const payload = Buffer.concat([Buffer.from("Exif\0\0"), Buffer.from(MARKER.repeat(4))]);
  const len = Buffer.alloc(2);
  len.writeUInt16BE(payload.length + 2);
  return Buffer.concat([jpeg.subarray(0, 2), Buffer.from([0xff, 0xe1]), len, payload, jpeg.subarray(2)]);
}

// ------------------------------------------------------------ fake Claude
const claudeCalls = [];
const fakeClaude = http.createServer((req, res) => {
  let raw = "";
  req.on("data", (c) => { raw += c; });
  req.on("end", () => {
    const body = JSON.parse(raw || "{}");
    claudeCalls.push({ headers: req.headers, body });
    const prompt = JSON.stringify(body.messages);
    let textOut;
    if (body.output_config?.format) { // label reading
      textOut = JSON.stringify({
        category: "wine", name: "Château Test", winery: "Domaine Exemple", year: "2019", type: "Red",
        spirit_type: "", grape: "Merlot", age: "", abv: "", label_box: { left: 100, top: 150, right: 500, bottom: 600 },
      });
    } else { // price lookup
      const atTotalWine = (body.tools?.[0]?.allowed_domains || []).includes("totalwine.com");
      if (prompt.includes("Rare Thing")) {
        textOut = atTotalWine ? '{"found": false}'
          : 'Found it. {"found": true, "price": "42.5", "store": "K&L", "url": "https://www.klwines.com/p/1", "vintage": ""}';
      } else {
        textOut = '{"found": true, "price": "18.99", "store": "Total Wine", "url": "https://www.totalwine.com/wine/p/123", "vintage": "2019"}';
      }
    }
    res.writeHead(200, { "Content-Type": "application/json", "request-id": "req_test" });
    res.end(JSON.stringify({
      id: "msg_test", type: "message", role: "assistant", model: body.model,
      content: [{ type: "text", text: textOut }], stop_reason: "end_turn", stop_sequence: null,
      usage: { input_tokens: 10, output_tokens: 10 },
    }));
  });
});

// ------------------------------------------------------------ the app, served like Hostinger would:
// web/ is the site's root folder, so the app is at /wine/
let site;
let siteUrl;
function serveWeb() {
  const dir = path.join(ROOT, "web");
  site = http.createServer((req, res) => {
    let p = decodeURIComponent(new URL(req.url, "http://x").pathname);
    if (p.endsWith("/")) p += "index.html";
    if (p === "/wine/config.js") {
      res.writeHead(200, { "Content-Type": "text/javascript" });
      return res.end(`window.WINE_CONFIG = { supabaseUrl: ${JSON.stringify(API)}, supabaseKey: ${JSON.stringify(PUB)} };`);
    }
    const file = path.join(dir, path.normalize(p));
    if (!file.startsWith(dir) || !fs.existsSync(file)) { res.writeHead(404); return res.end(); }
    if (fs.statSync(file).isDirectory()) { res.writeHead(301, { Location: `${p}/` }); return res.end(); }
    const type = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml" }[path.extname(file)] || "application/octet-stream";
    res.writeHead(200, { "Content-Type": type });
    fs.createReadStream(file).pipe(res);
  });
  return new Promise((r) => site.listen(0, "127.0.0.1", () => { siteUrl = `http://127.0.0.1:${site.address().port}/wine`; r(); }));
}

let browser;
before(async () => {
  await new Promise((r) => fakeClaude.listen(8765, "0.0.0.0", r));
  await serveWeb();
  await rest("DELETE", "/rest/v1/ratings?bottle_id=neq.x");
  await rest("DELETE", "/rest/v1/bottles?id=neq.x");
  await rest("DELETE", "/rest/v1/family?email=neq.x");
  const fam = await rest("POST", "/rest/v1/family", [
    // pasted with a space, capitals and a line break: the database cleans it up
    { email: " Josh@Example.com\n", name: "Joshua\n" },
    { email: "mom@example.com", name: "Mom" },
  ]);
  assert.equal(fam.status, 201, JSON.stringify(fam.body));
  // The local auth server loads the code email templates lazily, and until it
  // has, it mails the default link email. Keep sending throwaway emails (first a
  // sign-up, then a sign-in) until both come back with a code.
  for (let round = 0; round < 2; round++) {
    let ok = false;
    for (let i = 0; i < 20 && !ok; i++) {
      const t = Date.now();
      await fetch(`${API}/auth/v1/otp`, { method: "POST", headers: { apikey: PUB, "Content-Type": "application/json" },
        body: JSON.stringify({ email: "mom@example.com", create_user: true }) });
      ok = await latestCode("mom@example.com", t, 12).then(() => true, () => false);
      if (!ok) await new Promise((r) => setTimeout(r, 1500));
    }
    assert.ok(ok, "the local auth server never mailed a sign-in code");
  }
  browser = await chromium.launch();
});
after(async () => {
  await browser?.close();
  site?.close();
  fakeClaude.close();
});

async function phone() {
  const { defaultBrowserType, ...iphone } = devices["iPhone 13"];
  const ctx = await browser.newContext({ ...iphone, acceptDownloads: true });
  const page = await ctx.newPage();
  page.errors = [];
  page.on("pageerror", (e) => page.errors.push(String(e)));
  page.on("dialog", (d) => d.accept());
  await page.goto(siteUrl);
  return { ctx, page };
}

async function signIn(page, email) {
  const t = Date.now();
  await page.fill("#email-form input[name=email]", email);
  await page.click("#email-form button");
  await page.waitForSelector("#code-form:not([hidden])");
  await page.fill("#code-form input[name=code]", await latestCode(email, t));
  await page.click("#code-form button.primary");
  await page.waitForSelector("#app:not([hidden])");
}

const shot = (page, name) => page.screenshot({ path: path.join(SHOTS, `${name}.png`) });

// ------------------------------------------------------------ the tests
test("the database is closed to anyone not signed in", async () => {
  const r = await rest("GET", "/rest/v1/bottles?select=id", undefined, PUB);
  assert.ok(r.status >= 400, `anon read bottles: ${r.status}`);
  const fam = await rest("GET", "/rest/v1/family?select=email", undefined, PUB);
  assert.ok(fam.status >= 400, "anon read family");
  const ping = await rest("POST", "/rest/v1/rpc/keep_alive", {}, PUB);
  assert.equal(ping.status, 200, "keep-alive works with the public key");
  const fn = await fetch(`${API}/functions/v1/claude`, { method: "POST", headers: { apikey: PUB, "Content-Type": "application/json" }, body: '{"action":"status"}' });
  assert.equal(fn.status, 401, "the Claude function refuses callers who aren't signed in");
});

test("a stranger can't get a sign-in code", async () => {
  const { ctx, page } = await phone();
  await page.fill("#email-form input[name=email]", "stranger@example.com");
  await page.click("#email-form button");
  await page.waitForFunction(() => /family list/.test(document.querySelector("#signin-status").textContent));
  await shot(page, "01-stranger");
  await ctx.close();
});

let josh;
test("Joshua signs in with a code, adds a bottle by hand and rates it", async () => {
  josh = await phone();
  const { page } = josh;
  await shot(page, "02-sign-in");
  await signIn(page, "JOSH@example.com");
  assert.equal(await page.textContent("#me-name"), "Joshua");
  await page.click("#manual");
  await page.fill("#wine-form input[name=name]", "Rioja Reserva");
  await page.fill("#wine-form input[name=winery]", "Marqués de Cáceres");
  await page.fill("#wine-form input[name=year]", "2018");
  await page.selectOption("#wine-form select[name=type]", "Red");
  await page.fill("#wine-form input[name=price]", "$21.5");
  await page.click('#sheet-scale [data-score="9"]');
  await page.fill("#wine-form input[name=note]", "great with steak");
  await page.click("#save-btn");
  await page.waitForSelector("#sheet", { state: "hidden" });
  await page.waitForSelector(".card h3:text('Rioja Reserva')");
  const card = page.locator(".card", { hasText: "Rioja Reserva" });
  assert.match(await card.innerText(), /You: 9\/10 · Loved it/);
  assert.match(await card.innerText(), /\$21\.50 · Joshua paid/);
  const rows = (await rest("GET", "/rest/v1/bottles?select=*")).body;
  assert.equal(rows.length, 1);
  assert.equal(rows[0].added_by, "Joshua");
  assert.equal(rows[0].price, "21.50");
  const ratings = (await rest("GET", "/rest/v1/ratings?select=*")).body;
  assert.deepEqual(ratings.map((r) => [r.person, r.score, r.note]), [["Joshua", 9, "great with steak"]]);
  await shot(page, "03-first-bottle");
});

test("Add from photos: label read, cropped, priced, and the GPS data is stripped", async () => {
  const { page } = josh;
  // Two "photos": a dark label on a light bottle, with fake EXIF GPS in them.
  const maker = await browser.newPage({ viewport: { width: 600, height: 800 } });
  await maker.setContent(`<body style="margin:0;background:#e8dcc4"><div style="position:absolute;left:100px;top:150px;width:400px;height:450px;background:#701830;color:#fff;font:40px serif;display:grid;place-items:center">Château Test</div></body>`);
  const photo1 = withExif(await maker.screenshot({ type: "jpeg", quality: 90 }));
  const photo2 = withExif(await maker.screenshot({ type: "jpeg", quality: 60 }));
  await maker.close();
  claudeCalls.length = 0;
  await page.setInputFiles("#library", [
    { name: "IMG_1.jpg", mimeType: "image/jpeg", buffer: photo1 },
    { name: "IMG_2.jpg", mimeType: "image/jpeg", buffer: photo2 },
  ]);
  await page.waitForSelector("#sheet[open]");
  assert.match(await page.textContent("#sheet-title"), /1 of 2/);
  await page.waitForFunction(() => document.querySelector("#wine-form input[name=name]").value === "Château Test");
  await page.waitForFunction(() => document.querySelector("#wine-form input[name=price]").value === "18.99");
  assert.match(await page.textContent("#price-source"), /Total Wine/);
  assert.equal(await page.inputValue("#wine-form input[name=grape]"), "Merlot");
  // the label was cropped: the preview is about the size of the label box (400x450 plus a margin)
  const size = await page.$eval("#sheet-photo img", (img) => [img.naturalWidth, img.naturalHeight]);
  assert.ok(size[0] < 460 && size[1] < 520, `cropped to ${size}`);
  await shot(page, "04-label-read");
  // The function sent the photo to Claude with the key from its secrets, and the
  // server-side fallback turned on.
  const label = claudeCalls.find((c) => c.body.output_config?.format);
  assert.ok(label.headers["x-api-key"] === "test-key" || label.headers.authorization === "Bearer test-key");
  assert.match(label.headers["anthropic-beta"], /server-side-fallback-2026-07-01/);
  assert.equal(label.body.fallbacks, "default");
  assert.equal(label.body.model, "claude-sonnet-5-5");
  const imageSent = Buffer.from(label.body.messages[0].content[0].source.data, "base64");
  assert.ok(!imageSent.includes(MARKER), "EXIF went to Claude");
  await page.click('#sheet-scale [data-score="6"]');
  await page.click("#save-btn");
  // the second photo opens by itself
  await page.waitForFunction(() => /2 of 2/.test(document.querySelector("#sheet-title").textContent));
  await page.click("#wine-form button[value=cancel]");
  await page.waitForSelector("#sheet", { state: "hidden" });
  const saved = (await rest("GET", "/rest/v1/bottles?name=eq.Ch%C3%A2teau%20Test&select=*")).body[0];
  assert.equal(saved.photo, `${saved.id}.jpg`);
  assert.equal(saved.price_source, "Total Wine");
  assert.equal(saved.price_url, "https://www.totalwine.com/wine/p/123");
  const obj = await fetch(`${API}/storage/v1/object/labels/${saved.photo}`, { headers: { apikey: SECRET } });
  assert.equal(obj.status, 200);
  const stored = Buffer.from(await obj.arrayBuffer());
  assert.ok(!stored.includes(MARKER), "the stored photo still has the EXIF GPS marker");
  assert.equal((await rest("GET", "/rest/v1/bottles?select=id")).body.length, 2, "cancelled photo wasn't saved");
  await page.waitForSelector(".card img");
  await shot(page, "05-two-bottles");
});

test("Find price falls back to another store when Total Wine doesn't have it", async () => {
  const { page } = josh;
  await page.click(".card:has-text('Rioja Reserva') h3");
  await page.fill("#wine-form input[name=name]", "Rare Thing");
  await page.fill("#wine-form input[name=price]", "");
  await page.click("#price-btn");
  await page.waitForFunction(() => document.querySelector("#wine-form input[name=price]").value === "42.50");
  assert.match(await page.textContent("#price-source"), /K&L/);
  await page.click("#save-btn");
  await page.waitForSelector("#sheet", { state: "hidden" });
  const card = page.locator(".card", { hasText: "Rare Thing" });
  assert.match(await card.innerText(), /\$42\.50 · K&L/);
  assert.equal(await card.locator(".price a").getAttribute("href"), "https://www.klwines.com/p/1");
});

test("With no signal it says so, keeps what you typed, and saves on retry", async () => {
  const { ctx, page } = josh;
  await ctx.setOffline(true);
  await page.click(".card:has-text('Rare Thing') [data-score='3']");
  await page.waitForSelector("#banner:not([hidden])");
  assert.match(await page.textContent("#banner-text"), /No connection/);
  // the score went back to what was saved
  assert.match(await page.locator(".card", { hasText: "Rare Thing" }).innerText(), /You: 9\/10/);
  await page.click("#manual");
  await page.check("#wine-form input[name=category][value=spirit]");
  await page.fill("#wine-form input[name=name]", "Eagle Rare 10");
  await page.fill("#wine-form input[name=winery]", "Buffalo Trace");
  await page.selectOption("#wine-form select[name=type]", "Bourbon");
  await page.fill("#wine-form input[name=age]", "10 Year");
  await page.fill("#wine-form input[name=abv]", "90 proof");
  await page.click('#sheet-scale [data-score="8"]');
  await page.click("#save-btn");
  await page.waitForFunction(() => /No connection/.test(document.querySelector("#save-status").textContent));
  assert.ok(await page.isVisible("#sheet"), "the sheet stayed open");
  assert.equal(await page.inputValue("#wine-form input[name=name]"), "Eagle Rare 10");
  assert.match(await page.textContent("#sync-pill"), /No connection/);
  await shot(page, "06-offline");
  await ctx.setOffline(false);
  await page.click("#save-btn");
  await page.waitForSelector("#sheet", { state: "hidden" });
  const card = page.locator(".card", { hasText: "Eagle Rare 10" });
  assert.match(await card.innerText(), /Buffalo Trace · Bourbon · 10 Year · 45% · 90 proof/);
  assert.match(await card.innerText(), /You: 8\/10/);
  const spirits = (await rest("GET", "/rest/v1/bottles?category=eq.spirit&select=abv,age")).body;
  assert.deepEqual(spirits, [{ abv: "45", age: "10 Year" }]);
});

test("Mom sees Joshua's scores, adds her own, and can't change his", async () => {
  const mom = await phone();
  await signIn(mom.page, "mom@example.com");
  const card = mom.page.locator(".card", { hasText: "Eagle Rare 10" });
  assert.match(await card.innerText(), /Joshua: 8\/10 · Loved it/);
  await card.locator("[data-score='2']").click();
  await mom.page.waitForFunction(() => /You: 2\/10/.test(document.body.innerText));
  // Her session can't touch Joshua's rating, even by calling the API directly.
  const token = await mom.page.evaluate(() => JSON.parse(localStorage.getItem(Object.keys(localStorage).find((k) => k.endsWith("-auth-token")))).access_token);
  const auth = { Authorization: `Bearer ${token}` };
  const sneaky = await rest("PATCH", "/rest/v1/ratings?person=eq.Joshua", { score: 1 }, PUB, auth);
  assert.deepEqual(sneaky.body, []);
  const fake = await rest("POST", "/rest/v1/ratings", { bottle_id: (await rest("GET", "/rest/v1/bottles?select=id")).body[0].id, person: "Joshua", score: 1 }, PUB, auth);
  assert.ok(fake.status >= 400, "rated as someone else");
  const joshScores = (await rest("GET", "/rest/v1/ratings?person=eq.Joshua&select=score")).body.map((r) => r.score).sort();
  assert.deepEqual(joshScores, [6, 8, 9]);
  // Family loved: only bottles someone loved and nobody would skip
  await mom.page.click("[data-filter='family-love']");
  const names = await mom.page.locator(".card h3").allInnerTexts();
  assert.deepEqual(names, ["Rare Thing"]);
  await shot(mom.page, "07-mom");
  await mom.ctx.close();
  // Joshua's phone picks up Mom's score on refresh
  await josh.page.click("#sync-pill");
  await josh.page.waitForFunction(() => /Mom: 2\/10/.test(document.body.innerText));
});

test("CSV export has every rating", async () => {
  const { page } = josh;
  const [download] = await Promise.all([page.waitForEvent("download"), page.click("#export")]);
  const csv = fs.readFileSync(await download.path(), "utf8");
  const lines = csv.trim().split("\r\n");
  assert.match(lines[0], /^category,name,winery_or_distillery/);
  assert.equal(lines.length, 1 + 4); // 3 bottles; Eagle Rare has 2 ratings
  assert.match(csv, /Spirit,Eagle Rare 10,Buffalo Trace,,Bourbon,,10 Year,45,,,,Joshua,.*,Mom,2,Not for me/);
  assert.match(csv, /Rare Thing.*Joshua,9,Loved it,great with steak/);
});

test("Removing a bottle removes it, its ratings and its photo", async () => {
  const { page } = josh;
  const saved = (await rest("GET", "/rest/v1/bottles?name=eq.Ch%C3%A2teau%20Test&select=*")).body[0];
  await page.click(".card:has-text('Château Test') h3");
  await page.click("#delete-btn");
  await page.waitForSelector("#sheet", { state: "hidden" });
  await page.waitForFunction(() => !document.body.innerText.includes("Château Test"));
  assert.equal((await rest("GET", `/rest/v1/ratings?bottle_id=eq.${saved.id}`)).body.length, 0);
  await new Promise((r) => setTimeout(r, 500));
  const obj = await fetch(`${API}/storage/v1/object/labels/${saved.photo}`, { headers: { apikey: SECRET } });
  assert.ok(obj.status >= 400, "photo still there");
  assert.deepEqual(page.errors, []);
});

test("Signing out and back in keeps everything", async () => {
  const { page } = josh;
  await page.click("#me");
  await page.click("#signout");
  await page.waitForSelector("#signin:not([hidden])");
  await page.reload();
  await page.waitForSelector("#signin:not([hidden])");
  await signIn(page, "josh@example.com");
  assert.equal(await page.locator(".card").count(), 2);
  await shot(page, "08-back");
  await josh.ctx.close();
});
