// Label reading and price lookup for the family wine & spirits list.
//
// Only signed-in family members can call it: the caller's sign-in token is
// checked by asking the database who they are (public.my_name()).
// The Anthropic API key lives in this function's secrets, never in the app.
//
// Secrets (Supabase dashboard > Edge Functions > Secrets):
//   ANTHROPIC_API_KEY   required
//   LABEL_MODEL         optional, default claude-sonnet-5-5
//   PRICE_MODEL         optional, default LABEL_MODEL

import Anthropic from "npm:@anthropic-ai/sdk@1.23.0";

const LABEL_MODEL = Deno.env.get("LABEL_MODEL") || "claude-sonnet-5-5";
const PRICE_MODEL = Deno.env.get("PRICE_MODEL") || LABEL_MODEL;
const BASELINE_STORE = "totalwine.com";
const FALLBACK_BETA = "server-side-fallback-2026-07-01";

const WINE_TYPES = ["Red", "White", "Rosé", "Sparkling", "Dessert", "Other"];
const SPIRIT_TYPES = ["Bourbon", "Rye", "Scotch", "Irish Whiskey", "Japanese Whisky", "Other Whiskey",
  "Tequila", "Mezcal", "Gin", "Vodka", "Rum", "Brandy", "Cognac", "Liqueur", "Other"];
const IMAGE_RE = /^data:image\/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)$/;
const MAX_IMAGE_CHARS = 8_000_000;

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

const reply = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { ...CORS, "Content-Type": "application/json" } });

// ------------------------------------------------------------------ helpers

const text = (v: unknown, limit = 200) => (v == null ? "" : String(v).trim().slice(0, limit));
const category = (v: unknown) => (text(v, 10).toLowerCase() === "spirit" ? "spirit" : "wine");

export function cleanPrice(v: unknown): string {
  const t = text(v, 20).replace(/[$,]/g, "").trim();
  return /^\d{1,5}(\.\d{1,2})?$/.test(t) ? Number(t).toFixed(2) : "";
}

export function cleanAbv(v: unknown): string {
  let t = text(v, 20).toLowerCase().replace(/%|abv/g, "").trim();
  const proof = t.includes("proof");
  t = t.replace("proof", "").trim();
  if (!/^\d+(\.\d+)?$/.test(t)) return "";
  let n = Number(t);
  if (proof) n /= 2;
  if (!(n > 0 && n <= 100)) return "";
  return String(Math.round(n * 10) / 10);
}

const cleanUrl = (v: unknown) => {
  const u = text(v, 500);
  return /^https?:\/\//.test(u) ? u : "";
};

function publicKey(): string {
  const legacy = Deno.env.get("SUPABASE_ANON_KEY");
  if (legacy) return legacy;
  try {
    const keys = JSON.parse(Deno.env.get("SUPABASE_PUBLISHABLE_KEYS") || "{}");
    return keys.default || Object.values(keys)[0] as string || "";
  } catch {
    return Deno.env.get("SUPABASE_PUBLISHABLE_KEY") || "";
  }
}

// Who is calling? The database checks the sign-in token and the family list.
async function callerName(req: Request): Promise<string | null> {
  const auth = req.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) return null;
  const res = await fetch(`${Deno.env.get("SUPABASE_URL")}/rest/v1/rpc/my_name`, {
    method: "POST",
    headers: { apikey: publicKey(), Authorization: auth, "Content-Type": "application/json" },
    body: "{}",
  });
  if (!res.ok) return null;
  const name = await res.json();
  return typeof name === "string" && name ? name : null;
}

let client: Anthropic | null = null;
function anthropic(): Anthropic {
  client ??= new Anthropic({
    apiKey: Deno.env.get("ANTHROPIC_API_KEY"),
    baseURL: Deno.env.get("ANTHROPIC_BASE_URL") || undefined, // only set for tests
    maxRetries: 1,
  });
  return client;
}

// ------------------------------------------------------------------ label reading

const LABEL_SCHEMA = {
  type: "object",
  properties: {
    category: { type: "string", enum: ["wine", "spirit"],
      description: "spirit for whiskey, tequila, gin, rum, vodka, brandy, liqueur..." },
    name: { type: "string", description: "Name of the wine or spirit as printed, or empty" },
    winery: { type: "string", description: "Winery, or the distillery or brand for a spirit, or empty" },
    year: { type: "string", description: "Wine: vintage year, or empty (NV if non-vintage). " +
      "Spirit: empty unless a vintage or bottling year is printed" },
    type: { type: "string", enum: [...WINE_TYPES, ""], description: "Wine only; empty for a spirit" },
    spirit_type: { type: "string", enum: [...SPIRIT_TYPES, ""], description: "Spirit only; empty for a wine" },
    grape: { type: "string", description: "Wine only: grape variety or blend, or empty" },
    age: { type: "string", description: "Spirit only: age statement as printed, like '12 Year', " +
      "'4 Year', 'Reposado' is not an age; empty if none" },
    abv: { type: "string", description: "Spirit only: alcohol by volume in percent as a number, " +
      "like '45' (convert proof: 90 proof = 45), or empty" },
    label_box: {
      type: "object",
      description: "The front label, in pixels of this image: left, top, right, bottom. " +
        "All 0 if no label is visible.",
      properties: Object.fromEntries(["left", "top", "right", "bottom"].map((k) => [k, { type: "integer" }])),
      required: ["left", "top", "right", "bottom"],
      additionalProperties: false,
    },
  },
  required: ["category", "name", "winery", "year", "type", "spirit_type", "grape", "age", "abv", "label_box"],
  additionalProperties: false,
};

const LABEL_PROMPT =
  "This is a photo of a bottle label: a wine or a spirit (whiskey, tequila, gin, rum...). " +
  "First say which it is in category, then read what is printed on it and fill in the " +
  "fields for that kind of bottle. Use only what you can see or confidently infer from the " +
  "label (for example, a Chianti is Sangiovese and red; a Kentucky Straight Bourbon is a " +
  "Bourbon; a Single Malt Scotch is a Scotch). Leave a field empty rather than guess. " +
  "Also give the box around the front label (the paper label with the bottle's name), in " +
  "absolute pixel coordinates of this image, so the app can crop the photo to it.";

type Box = { left: number; top: number; right: number; bottom: number };

export function cleanBox(box: Record<string, unknown> | undefined, width: number, height: number): Box | null {
  if (!box) return null;
  let [left, top, right, bottom] = ["left", "top", "right", "bottom"].map((k) => Math.trunc(Number(box[k])));
  if ([left, top, right, bottom].some((n) => !Number.isFinite(n))) return null;
  if (width && height) {
    left = Math.max(0, Math.min(left, width));
    right = Math.max(0, Math.min(right, width));
    top = Math.max(0, Math.min(top, height));
    bottom = Math.max(0, Math.min(bottom, height));
  }
  if (right - left < 40 || bottom - top < 40) return null;
  if (width && height && (right - left) * (bottom - top) > 0.95 * width * height) return null; // already just the label
  return { left, top, right, bottom };
}

export function labelFields(data: Record<string, unknown>, width: number, height: number) {
  const out: Record<string, unknown> = {
    category: category(data.category),
    name: text(data.name), winery: text(data.winery), year: text(data.year, 20),
    type: "", grape: "", age: "", abv: "",
  };
  if (out.category === "spirit") {
    const t = text(data.spirit_type, 40);
    out.type = SPIRIT_TYPES.includes(t) ? t : "";
    out.age = text(data.age, 40);
    out.abv = cleanAbv(data.abv);
  } else {
    const t = text(data.type, 40);
    out.type = WINE_TYPES.includes(t) ? t : "";
    out.grape = text(data.grape);
  }
  out.label_box = cleanBox(data.label_box as Record<string, unknown>, width, height);
  return out;
}

async function readLabel(body: Record<string, unknown>) {
  const image = String(body.image || "");
  const m = image.length <= MAX_IMAGE_CHARS ? IMAGE_RE.exec(image) : null;
  if (!m) return reply(400, { error: "expected a JPEG, PNG or WebP photo" });
  const width = Math.max(0, Math.trunc(Number(body.width) || 0));
  const height = Math.max(0, Math.trunc(Number(body.height) || 0));
  const response = await anthropic().beta.messages.create({
    model: LABEL_MODEL,
    max_tokens: 2000,
    betas: [FALLBACK_BETA],
    fallbacks: "default",
    output_config: { effort: "low", format: { type: "json_schema", schema: LABEL_SCHEMA } },
    messages: [{
      role: "user",
      content: [
        { type: "image", source: { type: "base64", media_type: `image/${m[1]}`, data: m[2] } },
        { type: "text", text: LABEL_PROMPT + (width && height ? ` The image is ${width}x${height} pixels.` : "") },
      ],
    }],
    // deno-lint-ignore no-explicit-any
  } as any);
  if (response.stop_reason === "refusal") return reply(422, { error: "Claude couldn't read this label" });
  // deno-lint-ignore no-explicit-any
  const out = response.content.find((b: any) => b.type === "text") as { text: string } | undefined;
  return reply(200, labelFields(JSON.parse(out?.text || "{}"), width, height));
}

// ------------------------------------------------------------------ price lookup

const PRICE_PROMPT = `Find the current retail price in US dollars of this {kind}, for one 750 ml bottle:

{bottle}

{where}

{match} Ignore prices for other bottle sizes, cases, gift sets, or a different bottle
from the same producer.

When you're done, reply with only one JSON object and nothing else:
{"found": true, "price": "18.99", "store": "Total Wine", "url": "https://...", "vintage": "2021"}
or, if you couldn't find a trustworthy price:
{"found": false}`;

const WHERE_BASELINE = "Look only on Total Wine & More (totalwine.com). Use the regular " +
  "shelf price, not a mix-and-match or club price.";
const WHERE_ANYWHERE = "It isn't sold on Total Wine. Find the price at another well-known US " +
  "retailer (for example {stores}, Costco, or a big grocery chain). Prefer a store's own " +
  "product page over a price aggregator. Say which store it is in \"store\".";
const OTHER_STORES = { wine: "Wine.com, Drizly, BevMo, K&L", spirit: "Drizly, ReserveBar, Caskers, BevMo, K&L, Seelbach's" };
const MATCH = {
  wine: "Match the producer and the wine. If the exact vintage isn't listed, a nearby vintage " +
    "of the same wine is fine.",
  spirit: "Match the distillery and the exact expression: the same age statement, proof and " +
    "finish (a barrel-proof or 12-year bottling is a different product from the standard one).",
};

export function describeBottle(b: Record<string, unknown>): string {
  const keys: [string, string][] = category(b.category) === "spirit"
    ? [["name", "name"], ["winery", "distillery"], ["type", "spirit type"], ["age", "age"], ["abv", "ABV %"], ["year", "year"]]
    : [["name", "name"], ["winery", "winery"], ["year", "year"], ["type", "type"], ["grape", "grape"]];
  return keys.filter(([k]) => text(b[k])).map(([k, label]) => `${label}: ${text(b[k])}`).join("\n");
}

// The reply should be pure JSON, but tolerate prose or a code fence around it.
export function lastJsonObject(s: string): Record<string, unknown> | null {
  const found = [...(s || "").matchAll(/\{[^{}]*\}/g)].reverse();
  for (const m of found) {
    try {
      return JSON.parse(m[0]);
    } catch { /* keep looking */ }
  }
  return null;
}

async function lookUpPrice(body: Record<string, unknown>) {
  const bottle = (body.bottle || {}) as Record<string, unknown>;
  if (!text(bottle.name) && !text(bottle.winery)) return reply(400, { error: "give the bottle a name or maker first" });
  const kind = category(bottle.category);
  const baseline = body.where !== "anywhere";
  const tool: Record<string, unknown> = { type: "web_search_20260318", name: "web_search", max_uses: 4 };
  if (baseline) tool.allowed_domains = [BASELINE_STORE];
  const prompt = PRICE_PROMPT
    .replace("{kind}", kind === "spirit" ? "spirit" : "wine")
    .replace("{bottle}", describeBottle(bottle))
    .replace("{where}", baseline ? WHERE_BASELINE : WHERE_ANYWHERE.replace("{stores}", OTHER_STORES[kind]))
    .replace("{match}", MATCH[kind]);
  // deno-lint-ignore no-explicit-any
  let messages: any[] = [{ role: "user", content: prompt }];
  // deno-lint-ignore no-explicit-any
  let response: any;
  for (let i = 0; i < 3; i++) { // resume searches that pause
    response = await anthropic().beta.messages.create({
      model: PRICE_MODEL,
      max_tokens: 8000,
      betas: [FALLBACK_BETA],
      fallbacks: "default",
      output_config: { effort: "low" },
      tools: [tool],
      messages,
      // deno-lint-ignore no-explicit-any
    } as any);
    if (response.stop_reason !== "pause_turn") break;
    messages = [...messages, { role: "assistant", content: response.content }];
  }
  const none = { price: "" };
  if (response.stop_reason === "refusal") return reply(200, none);
  // deno-lint-ignore no-explicit-any
  const said = response.content.filter((b: any) => b.type === "text").map((b: any) => b.text).join("");
  const data = lastJsonObject(said);
  const price = data?.found ? cleanPrice(data.price) : "";
  if (!price) return reply(200, none);
  let url = cleanUrl(data!.url);
  let store = text(data!.store, 80);
  if (baseline) {
    store = "Total Wine";
    if (url && !new URL(url).hostname.endsWith(BASELINE_STORE)) url = "";
  } else if (!store) {
    store = url ? new URL(url).hostname.replace(/^www\./, "") : "Online";
  }
  return reply(200, {
    price, price_source: store, price_url: url,
    price_checked_at: new Date().toISOString(), vintage: text(data!.vintage, 20),
  });
}

// ------------------------------------------------------------------ entry point

Deno.serve(async (req) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: CORS });
  if (req.method !== "POST") return reply(405, { error: "POST only" });
  try {
    if (!(await callerName(req))) return reply(401, { error: "sign in with a family email first" });
    const body = await req.json().catch(() => ({}));
    if (body.action === "status") return reply(200, { enabled: !!Deno.env.get("ANTHROPIC_API_KEY") });
    if (!Deno.env.get("ANTHROPIC_API_KEY")) {
      return reply(503, { error: "Label reading and prices aren't set up yet (no ANTHROPIC_API_KEY secret)." });
    }
    if (body.action === "label") return await readLabel(body);
    if (body.action === "price") return await lookUpPrice(body);
    return reply(400, { error: "unknown action" });
  } catch (e) {
    console.error("claude function failed:", e);
    return reply(502, { error: "Claude couldn't be reached right now. Try again." });
  }
});
