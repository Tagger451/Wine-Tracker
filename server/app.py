"""Family wine & spirits list: a small self-hosted server.

Stores bottles (wine or spirits) and per-person ratings in SQLite, serves the phone app,
accepts offline changes through /api/sync, takes daily backups and
exports CSV. Label reading and price lookup use Claude when
ANTHROPIC_API_KEY is set.

Only dependency outside the standard library: the `anthropic` SDK,
and only for label reading and price lookup.
"""

import base64
import csv
import io
import json
import logging
import mimetypes
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("wine")

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data"))
DB_PATH = DATA_DIR / "wine.db"
PHOTO_DIR = DATA_DIR / "photos"
BACKUP_DIR = DATA_DIR / "backups"
BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP") or "14")
BACKUP_EVERY_SECONDS = 24 * 60 * 60
MAX_BODY = 15 * 1024 * 1024  # photos are resized on the phone; this is a guard
LABEL_MODEL = os.environ.get("LABEL_MODEL") or "claude-opus-5-5"
PRICE_MODEL = os.environ.get("PRICE_MODEL") or LABEL_MODEL
BASELINE_STORE = "totalwine.com"

VERDICTS = ("love", "fine", "skip")
# Ratings are a 1-10 score, grouped into the three verdicts the filters use.
# A rating with only a verdict (an older phone, or a rating from before scores)
# gets the middle score of its group.
MID_SCORE = {"skip": 3, "fine": 6, "love": 9}


def verdict_for(score):
    if 1 <= score <= 4:
        return "skip"
    if 5 <= score <= 7:
        return "fine"
    if 8 <= score <= 10:
        return "love"
    return ""
# Every bottle has a category. Wines and spirits share one table: `winery` is the
# distillery for a spirit and `type` is its spirit type (Bourbon, Gin...).
CATEGORIES = ("wine", "spirit")
WINE_TYPES = ["Red", "White", "Rosé", "Sparkling", "Dessert", "Other"]
SPIRIT_TYPES = ["Bourbon", "Rye", "Scotch", "Irish Whiskey", "Japanese Whisky", "Other Whiskey",
                "Tequila", "Mezcal", "Gin", "Vodka", "Rum", "Brandy", "Cognac", "Liqueur", "Other"]
WINE_FIELDS = ("name", "winery", "year", "type", "grape")
# Spirit details: age statement as printed ("12 yr", "NAS") and ABV in percent ("45", "62.3").
SPIRIT_FIELDS = ("age", "abv")
# Columns an older app version doesn't send: kept as they are when they're missing.
NEWER_FIELDS = ("category",) + SPIRIT_FIELDS
ABV_RE = re.compile(r"^\d{1,2}(\.\d)?$|^100$")
# price is kept as text ("18.99") so a phone can never round it; source says where it came from
PRICE_FIELDS = ("price", "price_source", "price_url", "price_checked_at")
PRICE_RE = re.compile(r"^\d{1,5}(\.\d{1,2})?$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PHOTO_RE = re.compile(r"^data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS wines (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    winery      TEXT NOT NULL DEFAULT '',
    year        TEXT NOT NULL DEFAULT '',
    type        TEXT NOT NULL DEFAULT '',
    grape       TEXT NOT NULL DEFAULT '',
    price       TEXT NOT NULL DEFAULT '',
    price_source TEXT NOT NULL DEFAULT '',
    price_url   TEXT NOT NULL DEFAULT '',
    price_checked_at TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT 'wine',
    age         TEXT NOT NULL DEFAULT '',
    abv         TEXT NOT NULL DEFAULT '',
    photo       TEXT NOT NULL DEFAULT '',
    added_by    TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    deleted     INTEGER NOT NULL DEFAULT 0,
    rev         INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ratings (
    wine_id     TEXT NOT NULL,
    person      TEXT NOT NULL,
    verdict     TEXT NOT NULL DEFAULT '',
    score       INTEGER NOT NULL DEFAULT 0,
    note        TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL,
    rev         INTEGER NOT NULL,
    PRIMARY KEY (wine_id, person)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS wines_rev ON wines(rev);
CREATE INDEX IF NOT EXISTS ratings_rev ON ratings(rev);
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def clean_text(value, limit=200):
    if value is None:
        return ""
    return str(value).strip()[:limit]


def clean_price(value):
    """'$18.99', '18.9', 18.99 -> '18.99'; anything else -> ''."""
    text = clean_text(value, 20).replace("$", "").replace(",", "").strip()
    if not PRICE_RE.match(text):
        return ""
    return f"{float(text):.2f}"


def clean_abv(value):
    """'45', '45%', 45.0, '90 proof' -> '45'; anything else -> ''."""
    text = clean_text(value, 20).lower().replace("%", "").replace("abv", "").strip()
    proof = "proof" in text
    text = text.replace("proof", "").strip()
    try:
        number = float(text)
    except ValueError:
        return ""
    if proof:
        number /= 2
    if not 0 < number <= 100:
        return ""
    out = f"{number:.1f}".removesuffix(".0")
    return out if ABV_RE.match(out) else ""


def clean_category(value):
    value = clean_text(value, 10).lower()
    return value if value in CATEGORIES else "wine"


def clean_url(value):
    url = clean_text(value, 500)
    return url if url.startswith("https://") or url.startswith("http://") else ""


def normalize_person(name):
    """Same name always means the same person: trim, collapse spaces, title-case."""
    name = re.sub(r"\s+", " ", clean_text(name, 40))
    return name[:1].upper() + name[1:] if name else ""


class Store:
    """All database access. One connection guarded by a lock: plenty for a family."""

    def __init__(self, db_path=DB_PATH, photo_dir=PHOTO_DIR, backup_dir=BACKUP_DIR):
        self.db_path = Path(db_path)
        self.photo_dir = Path(photo_dir)
        self.backup_dir = Path(backup_dir)
        for d in (self.db_path.parent, self.photo_dir, self.backup_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self._migrate()
        self.db.commit()

    def _migrate(self):
        """Add columns that newer versions need to a database made by an older one."""
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(wines)")}
        for col in PRICE_FIELDS:
            if col not in have:
                self.db.execute(f"ALTER TABLE wines ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        # Spirits: every bottle from before is a wine.
        if "category" not in have:
            self.db.execute("ALTER TABLE wines ADD COLUMN category TEXT NOT NULL DEFAULT 'wine'")
        for col in SPIRIT_FIELDS:
            if col not in have:
                self.db.execute(f"ALTER TABLE wines ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(ratings)")}
        if "score" not in have:
            self.db.execute("ALTER TABLE ratings ADD COLUMN score INTEGER NOT NULL DEFAULT 0")
        # Ratings from before scores: give each the middle of its group, and a new rev
        # so every phone picks the score up on its next sync.
        old = self.db.execute(
            "SELECT wine_id, person, verdict FROM ratings WHERE score = 0 AND verdict != ''").fetchall()
        for r in old:
            self.db.execute("UPDATE ratings SET score=?, rev=? WHERE wine_id=? AND person=?",
                            (MID_SCORE.get(r["verdict"], 0), self._next_rev(), r["wine_id"], r["person"]))

    # -- revisions: a server-side counter, so phone clocks never matter for "what changed"
    def _next_rev(self):
        row = self.db.execute("SELECT value FROM meta WHERE key='rev'").fetchone()
        rev = int(row["value"]) + 1 if row else 1
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('rev', ?)", (str(rev),))
        return rev

    def current_rev(self):
        row = self.db.execute("SELECT value FROM meta WHERE key='rev'").fetchone()
        return int(row["value"]) if row else 0

    def _save_photo(self, wine_id, data_url):
        m = PHOTO_RE.match(data_url or "")
        if not m:
            return ""
        ext = "jpg" if m.group(1) == "jpeg" else m.group(1)
        try:
            raw = base64.b64decode(m.group(2), validate=True)
        except ValueError:
            return ""
        path = self.photo_dir / f"{wine_id}.{ext}"
        path.write_bytes(raw)
        return f"/photos/{path.name}"

    def upsert_wine(self, w):
        wine_id = clean_text(w.get("id"), 64)
        if not ID_RE.match(wine_id):
            raise ValueError("bad wine id")
        updated_at = clean_text(w.get("updated_at"), 40) or now_iso()
        existing = self.db.execute("SELECT * FROM wines WHERE id=?", (wine_id,)).fetchone()
        # Last write wins, by the time the change was made on the phone.
        if existing and existing["updated_at"] >= updated_at:
            return False
        photo = existing["photo"] if existing else ""
        if w.get("photo_data"):
            photo = self._save_photo(wine_id, w["photo_data"]) or photo
        fields = {f: clean_text(w.get(f), 20 if f == "year" else 200) for f in WINE_FIELDS}
        fields.update(
            price=clean_price(w.get("price")),
            price_source=clean_text(w.get("price_source"), 80),
            price_url=clean_url(w.get("price_url")),
            price_checked_at=clean_text(w.get("price_checked_at"), 40),
            category=clean_category(w.get("category")),
            age=clean_text(w.get("age"), 40),
            abv=clean_abv(w.get("abv")),
        )
        # A phone still on an older app doesn't know these fields: don't wipe them.
        if existing:
            for f in NEWER_FIELDS:
                if f not in w:
                    fields[f] = existing[f]
        rev = self._next_rev()
        self.db.execute(
            """INSERT INTO wines(id, name, winery, year, type, grape, price, price_source,
                                 price_url, price_checked_at, category, age, abv, photo, added_by,
                                 created_at, updated_at, deleted, rev)
               VALUES(:id, :name, :winery, :year, :type, :grape, :price, :price_source,
                      :price_url, :price_checked_at, :category, :age, :abv, :photo, :added_by,
                      :created_at, :updated_at, :deleted, :rev)
               ON CONFLICT(id) DO UPDATE SET
                 name=:name, winery=:winery, year=:year, type=:type, grape=:grape,
                 price=:price, price_source=:price_source, price_url=:price_url,
                 price_checked_at=:price_checked_at, category=:category, age=:age, abv=:abv,
                 photo=:photo, updated_at=:updated_at, deleted=:deleted, rev=:rev""",
            {
                "id": wine_id, **fields, "photo": photo,
                "added_by": normalize_person(w.get("added_by")),
                "created_at": clean_text(w.get("created_at"), 40) or updated_at,
                "updated_at": updated_at,
                "deleted": 1 if w.get("deleted") else 0,
                "rev": rev,
            },
        )
        return True

    def upsert_rating(self, r):
        wine_id = clean_text(r.get("wine_id"), 64)
        person = normalize_person(r.get("person"))
        verdict = clean_text(r.get("verdict"), 10)
        if not ID_RE.match(wine_id) or not person:
            raise ValueError("bad rating")
        if verdict and verdict not in VERDICTS:
            raise ValueError("bad verdict")
        raw_score = r.get("score")
        if raw_score in (None, "", 0, "0"):
            score = MID_SCORE.get(verdict, 0)
        else:
            try:
                score = int(raw_score)
            except (TypeError, ValueError):
                raise ValueError("bad score") from None
            if not 1 <= score <= 10:
                raise ValueError("bad score")
            verdict = verdict_for(score)
        updated_at = clean_text(r.get("updated_at"), 40) or now_iso()
        existing = self.db.execute(
            "SELECT updated_at FROM ratings WHERE wine_id=? AND person=?", (wine_id, person)
        ).fetchone()
        if existing and existing["updated_at"] >= updated_at:
            return False
        rev = self._next_rev()
        self.db.execute(
            """INSERT INTO ratings(wine_id, person, verdict, score, note, updated_at, rev)
               VALUES(?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(wine_id, person) DO UPDATE SET
                 verdict=excluded.verdict, score=excluded.score, note=excluded.note,
                 updated_at=excluded.updated_at, rev=excluded.rev""",
            (wine_id, person, verdict, score, clean_text(r.get("note"), 500), updated_at, rev),
        )
        return True

    def sync(self, since, wines, ratings):
        """Apply the phone's changes, then return everything newer than `since`."""
        with self.lock:
            applied = 0
            try:
                for w in wines or []:
                    applied += self.upsert_wine(w)
                for r in ratings or []:
                    applied += self.upsert_rating(r)
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            since = int(since or 0)
            wine_rows = self.db.execute(
                "SELECT * FROM wines WHERE rev > ? ORDER BY rev", (since,)).fetchall()
            rating_rows = self.db.execute(
                "SELECT * FROM ratings WHERE rev > ? ORDER BY rev", (since,)).fetchall()
            return {
                "applied": applied,
                "rev": self.current_rev(),
                "wines": [dict(r) for r in wine_rows],
                "ratings": [dict(r) for r in rating_rows],
                "server_time": now_iso(),
            }

    def people(self):
        with self.lock:
            rows = self.db.execute(
                "SELECT DISTINCT person FROM ratings UNION SELECT DISTINCT added_by FROM wines "
                "WHERE added_by != '' ORDER BY 1").fetchall()
        return [r[0] for r in rows if r[0]]

    def export_csv(self):
        with self.lock:
            rows = self.db.execute(
                """SELECT w.category, w.name, w.winery, w.year, w.type, w.grape, w.age, w.abv,
                          w.price, w.price_source,
                          w.price_url, w.added_by, w.created_at,
                          r.person, r.score, r.verdict, r.note, r.updated_at
                   FROM wines w LEFT JOIN ratings r ON r.wine_id = w.id
                   WHERE w.deleted = 0 ORDER BY w.name, r.person""").fetchall()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["category", "name", "winery_or_distillery", "year", "type", "grape",
                         "age", "abv", "price", "price_from",
                         "price_link", "added_by", "added_at",
                         "person", "score", "verdict", "note", "rated_at"])
        labels = {"love": "Loved it", "fine": "It's fine", "skip": "Not for me"}
        for r in rows:
            r = list(r)
            r[0] = "Spirit" if r[0] == "spirit" else "Wine"
            r[14] = r[14] or ""  # 0 = no score
            r[15] = labels.get(r[15], r[15] or "")
            writer.writerow(["" if v is None else v for v in r])
        return out.getvalue()

    def backup(self, when=None):
        """Copy the live database with SQLite's online backup, keep the newest BACKUP_KEEP."""
        stamp = (when or datetime.now()).strftime("%Y-%m-%d")
        target = self.backup_dir / f"wine-{stamp}.db"
        with self.lock:
            dest = sqlite3.connect(target)
            try:
                self.db.backup(dest)
            finally:
                dest.close()
        backups = sorted(self.backup_dir.glob("wine-*.db"))
        for old in backups[:-BACKUP_KEEP]:
            old.unlink()
        return target

    def last_backup(self):
        backups = sorted(self.backup_dir.glob("wine-*.db"))
        return backups[-1].name if backups else None


def backup_loop(store, stop_event):
    """Back up at start-up if today's backup is missing, then once a day."""
    while not stop_event.is_set():
        today = f"wine-{datetime.now():%Y-%m-%d}.db"
        if not (store.backup_dir / today).exists():
            try:
                path = store.backup(datetime.now())
                log.info("backup written: %s", path.name)
            except Exception:
                log.exception("backup failed")
        stop_event.wait(min(BACKUP_EVERY_SECONDS, 3600))


# ---------------------------------------------------------------- label reading

LABEL_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": ["wine", "spirit"],
                     "description": "spirit for whiskey, tequila, gin, rum, vodka, brandy, liqueur..."},
        "name": {"type": "string", "description": "Name of the wine or spirit as printed, or empty"},
        "winery": {"type": "string", "description": "Winery, or the distillery or brand for a spirit, or empty"},
        "year": {"type": "string", "description": "Wine: vintage year, or empty (NV if non-vintage). "
                                                  "Spirit: empty unless a vintage or bottling year is printed"},
        "type": {"type": "string", "enum": WINE_TYPES + [""], "description": "Wine only; empty for a spirit"},
        "spirit_type": {"type": "string", "enum": SPIRIT_TYPES + [""], "description": "Spirit only; empty for a wine"},
        "grape": {"type": "string", "description": "Wine only: grape variety or blend, or empty"},
        "age": {"type": "string", "description": "Spirit only: age statement as printed, like '12 Year', "
                                                 "'4 Year', 'Reposado' is not an age; empty if none"},
        "abv": {"type": "string", "description": "Spirit only: alcohol by volume in percent as a number, "
                                                 "like '45' (convert proof: 90 proof = 45), or empty"},
        "label_box": {
            "type": "object",
            "description": "The front label, in pixels of this image: left, top, right, bottom. "
                           "All 0 if no label is visible.",
            "properties": {k: {"type": "integer"} for k in ("left", "top", "right", "bottom")},
            "required": ["left", "top", "right", "bottom"],
            "additionalProperties": False,
        },
    },
    "required": ["category", "name", "winery", "year", "type", "spirit_type", "grape", "age", "abv",
                 "label_box"],
    "additionalProperties": False,
}

LABEL_PROMPT = (
    "This is a photo of a bottle label: a wine or a spirit (whiskey, tequila, gin, rum...). "
    "First say which it is in category, then read what is printed on it and fill in the "
    "fields for that kind of bottle. Use only what you can see or confidently infer from the "
    "label (for example, a Chianti is Sangiovese and red; a Kentucky Straight Bourbon is a "
    "Bourbon; a Single Malt Scotch is a Scotch). Leave a field empty rather than guess. "
    "Also give the box around the front label (the paper label with the bottle's name), in "
    "absolute pixel coordinates of this image, so the app can crop the photo to it."
)


def clean_box(box, width, height):
    """A label box the phone can crop to, clamped to the image, or None if it isn't usable."""
    try:
        left, top, right, bottom = (int(box[k]) for k in ("left", "top", "right", "bottom"))
    except (TypeError, KeyError, ValueError):
        return None
    if width and height:
        left, right = max(0, min(left, width)), max(0, min(right, width))
        top, bottom = max(0, min(top, height)), max(0, min(bottom, height))
    if right - left < 40 or bottom - top < 40:
        return None
    if width and height and (right - left) * (bottom - top) > 0.95 * width * height:
        return None  # already just the label: nothing to crop
    return {"left": left, "top": top, "right": right, "bottom": bottom}


def label_reading_enabled():
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def read_label(data_url, client=None, width=0, height=0):
    """Send the label photo to Claude and return the parsed fields, plus label_box
    (or None) for cropping. width/height are the photo's size, as the phone sent it."""
    m = PHOTO_RE.match(data_url or "")
    if not m:
        raise ValueError("expected a JPEG, PNG or WebP data URL")
    import anthropic  # imported lazily so the server runs without a key

    client = client or anthropic.Anthropic()
    response = client.beta.messages.create(
        model=LABEL_MODEL,
        max_tokens=2000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": LABEL_SCHEMA}},
        messages=[{
            "role": "user",
            "content": [
                {"type": "image", "source": {
                    "type": "base64", "media_type": f"image/{m.group(1)}", "data": m.group(2)}},
                {"type": "text", "text": LABEL_PROMPT + (
                    f" The image is {width}x{height} pixels." if width and height else "")},
            ],
        }],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("Claude couldn't read this label")
    text = next((b.text for b in response.content if b.type == "text"), "")
    data = json.loads(text)
    out = {f: clean_text(data.get(f), 20 if f == "year" else 200) for f in WINE_FIELDS}
    out["category"] = clean_category(data.get("category"))
    if out["category"] == "spirit":
        spirit_type = clean_text(data.get("spirit_type"), 40)
        out["type"] = spirit_type if spirit_type in SPIRIT_TYPES else ""
        out["grape"] = ""
        out["age"] = clean_text(data.get("age"), 40)
        out["abv"] = clean_abv(data.get("abv"))
    else:
        out["type"] = out["type"] if out["type"] in WINE_TYPES else ""
        out["age"] = out["abv"] = ""
    out["label_box"] = clean_box(data.get("label_box"), width, height)
    return out


# ---------------------------------------------------------------- price lookup

PRICE_PROMPT = """Find the current retail price in US dollars of this {kind}, for one 750 ml bottle:

{wine}

{where}

{match} Ignore prices for other bottle sizes, cases, gift sets, or a different bottle
from the same producer.

When you're done, reply with only one JSON object and nothing else:
{{"found": true, "price": "18.99", "store": "Total Wine", "url": "https://...", "vintage": "2021"}}
or, if you couldn't find a trustworthy price:
{{"found": false}}"""

WHERE_BASELINE = ("Look only on Total Wine & More (totalwine.com). Use the regular "
                  "shelf price, not a mix-and-match or club price.")
WHERE_ANYWHERE = ("It isn't sold on Total Wine. Find the price at another well-known US "
                  "retailer (for example {stores}, Costco, or a big grocery chain). Prefer a "
                  "store's own product page over a price aggregator. Say which store it is "
                  "in \"store\".")
OTHER_STORES = {"wine": "Wine.com, Drizly, BevMo, K&L",
                "spirit": "Drizly, ReserveBar, Caskers, BevMo, K&L, Seelbach's"}
MATCH = {"wine": "Match the producer and the wine. If the exact vintage isn't listed, a "
                 "nearby vintage of the same wine is fine.",
         "spirit": "Match the distillery and the exact expression: the same age statement, "
                   "proof and finish (a barrel-proof or 12-year bottling is a different "
                   "product from the standard one)."}


def price_lookup_enabled():
    return label_reading_enabled()


def _describe_wine(w):
    if clean_category(w.get("category")) == "spirit":
        keys = {"name": "name", "winery": "distillery", "type": "spirit type", "age": "age",
                "abv": "ABV %", "year": "year"}
    else:
        keys = {k: k for k in WINE_FIELDS}
    parts = [f"{label}: {clean_text(w.get(k))}" for k, label in keys.items() if clean_text(w.get(k))]
    return "\n".join(parts)


def _last_json_object(text):
    """The reply should be pure JSON, but tolerate prose or a code fence around it."""
    for m in reversed(list(re.finditer(r"\{[^{}]*\}", text or ""))):
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            continue
    return None


def _search_price(client, wine_text, where, allowed_domains=None, category="wine"):
    tool = {"type": "web_search_20260318", "name": "web_search", "max_uses": 5}
    if allowed_domains:
        tool["allowed_domains"] = allowed_domains
    prompt = PRICE_PROMPT.format(kind="spirit" if category == "spirit" else "wine",
                                 wine=wine_text, where=where, match=MATCH[category])
    messages = [{"role": "user", "content": prompt}]
    for _ in range(4):  # resume server-side search turns that pause
        response = client.beta.messages.create(
            model=PRICE_MODEL,
            max_tokens=8000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low"},
            tools=[tool],
            messages=messages,
        )
        if response.stop_reason != "pause_turn":
            break
        messages = messages + [{"role": "assistant", "content": response.content}]
    if response.stop_reason == "refusal":
        return None
    text = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
    data = _last_json_object(text)
    if not data or not data.get("found"):
        return None
    price = clean_price(data.get("price"))
    if not price:
        return None
    return {"price": price, "store": clean_text(data.get("store"), 80),
            "url": clean_url(data.get("url")), "vintage": clean_text(data.get("vintage"), 20)}


def look_up_price(wine, client=None):
    """Total Wine first; if it isn't there, the best price Claude can find elsewhere.

    Returns {"price", "price_source", "price_url", "price_checked_at", "vintage"}
    or None when nothing trustworthy turned up.
    """
    wine_text = _describe_wine(wine or {})
    category = clean_category((wine or {}).get("category"))
    if not clean_text((wine or {}).get("name")) and not clean_text((wine or {}).get("winery")):
        raise ValueError("give the bottle a name or maker first")
    import anthropic  # imported lazily so the server runs without a key

    client = client or anthropic.Anthropic()
    hit = _search_price(client, wine_text, WHERE_BASELINE, [BASELINE_STORE], category)
    if hit:
        hit["store"] = "Total Wine"
        if hit["url"] and BASELINE_STORE not in urlparse(hit["url"]).netloc:
            hit["url"] = ""
    else:
        hit = _search_price(client, wine_text, WHERE_ANYWHERE.format(stores=OTHER_STORES[category]),
                            category=category)
        if hit and not hit["store"]:
            hit["store"] = urlparse(hit["url"]).netloc.removeprefix("www.") if hit["url"] else "Online"
    if not hit:
        return None
    return {"price": hit["price"], "price_source": hit["store"], "price_url": hit["url"],
            "price_checked_at": now_iso(), "vintage": hit["vintage"]}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    store: Store = None
    server_version = "WineList/1.0"

    def log_message(self, fmt, *args):
        if self.path.startswith("/api/health"):
            return  # the Docker health check would fill the log
        log.info("%s %s", self.address_string(), fmt % args)

    def _send(self, status, body, content_type="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("request too large")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw or b"{}")

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/health":
            return self._send(200, {"ok": True, "rev": self.store.current_rev(),
                                    "last_backup": self.store.last_backup()})
        if path == "/api/config":
            return self._send(200, {"label_reading": label_reading_enabled(),
                                    "price_lookup": price_lookup_enabled(),
                                    "people": self.store.people()})
        if path == "/api/export.csv":
            name = f"bottle-list-{datetime.now():%Y-%m-%d}.csv"
            return self._send(200, self.store.export_csv(), "text/csv; charset=utf-8",
                              {"Content-Disposition": f'attachment; filename="{name}"'})
        if path.startswith("/photos/"):
            return self._file(self.store.photo_dir, path[len("/photos/"):], cache=True)
        if path == "/":
            path = "/index.html"
        return self._file(STATIC_DIR, path.lstrip("/"))

    do_HEAD = do_GET

    def _file(self, base, rel, cache=False):
        target = (base / rel).resolve()
        if base.resolve() not in target.parents or not target.is_file():
            return self._send(404, {"error": "not found"})
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix == ".webmanifest":
            ctype = "application/manifest+json"
        headers = {"Cache-Control": "public, max-age=31536000, immutable" if cache else "no-cache"}
        if target.name == "sw.js":
            headers["Service-Worker-Allowed"] = "/"
        return self._send(200, target.read_bytes(), ctype, headers)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self._json_body()
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"error": str(e)})
        if path == "/api/sync":
            try:
                result = self.store.sync(body.get("since"), body.get("wines"), body.get("ratings"))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, result)
        if path == "/api/label":
            if not label_reading_enabled():
                return self._send(503, {"error": "label reading is off (no ANTHROPIC_API_KEY)"})
            try:
                try:
                    width, height = int(body.get("width") or 0), int(body.get("height") or 0)
                except (TypeError, ValueError):
                    width = height = 0
                return self._send(200, read_label(body.get("image"), width=width, height=height))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:  # network, auth, refusal: the user can still type it in
                log.warning("label reading failed: %s", e)
                return self._send(502, {"error": "couldn't read the label, please type it in"})
        if path == "/api/price":
            if not price_lookup_enabled():
                return self._send(503, {"error": "price lookup is off (no ANTHROPIC_API_KEY)"})
            try:
                found = look_up_price(body)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:  # network, auth: the user can still type a price in
                log.warning("price lookup failed: %s", e)
                return self._send(502, {"error": "couldn't look up a price right now"})
            return self._send(200, found or {"price": ""})
        return self._send(404, {"error": "not found"})


def make_server(host="0.0.0.0", port=8080, store=None):
    store = store or Store()
    handler = type("BoundHandler", (Handler,), {"store": store})
    return ThreadingHTTPServer((host, port), handler), store


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    port = int(os.environ.get("PORT", "8080"))
    httpd, store = make_server(port=port)
    stop = threading.Event()
    threading.Thread(target=backup_loop, args=(store, stop), daemon=True).start()
    log.info("wine list on port %d, data in %s, label reading %s",
             port, DATA_DIR, "on" if label_reading_enabled() else "off")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        httpd.server_close()


if __name__ == "__main__":
    main()
