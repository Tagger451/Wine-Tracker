"""Family wine list: a small self-hosted server.

Stores wines and per-person ratings in SQLite, serves the phone app,
accepts offline changes through /api/sync, takes daily backups and
exports CSV. Label reading uses Claude when ANTHROPIC_API_KEY is set.

Only dependency outside the standard library: the `anthropic` SDK,
and only for label reading.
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
BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", "14"))
BACKUP_EVERY_SECONDS = 24 * 60 * 60
MAX_BODY = 15 * 1024 * 1024  # photos are resized on the phone; this is a guard
LABEL_MODEL = os.environ.get("LABEL_MODEL", "claude-opus-5-5")

VERDICTS = ("love", "fine", "skip")
WINE_FIELDS = ("name", "winery", "year", "type", "grape")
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
        self.db.commit()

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
        rev = self._next_rev()
        self.db.execute(
            """INSERT INTO wines(id, name, winery, year, type, grape, photo, added_by,
                                 created_at, updated_at, deleted, rev)
               VALUES(:id, :name, :winery, :year, :type, :grape, :photo, :added_by,
                      :created_at, :updated_at, :deleted, :rev)
               ON CONFLICT(id) DO UPDATE SET
                 name=:name, winery=:winery, year=:year, type=:type, grape=:grape,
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
        updated_at = clean_text(r.get("updated_at"), 40) or now_iso()
        existing = self.db.execute(
            "SELECT updated_at FROM ratings WHERE wine_id=? AND person=?", (wine_id, person)
        ).fetchone()
        if existing and existing["updated_at"] >= updated_at:
            return False
        rev = self._next_rev()
        self.db.execute(
            """INSERT INTO ratings(wine_id, person, verdict, note, updated_at, rev)
               VALUES(?, ?, ?, ?, ?, ?)
               ON CONFLICT(wine_id, person) DO UPDATE SET
                 verdict=excluded.verdict, note=excluded.note,
                 updated_at=excluded.updated_at, rev=excluded.rev""",
            (wine_id, person, verdict, clean_text(r.get("note"), 500), updated_at, rev),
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
                """SELECT w.name, w.winery, w.year, w.type, w.grape, w.added_by, w.created_at,
                          r.person, r.verdict, r.note, r.updated_at
                   FROM wines w LEFT JOIN ratings r ON r.wine_id = w.id
                   WHERE w.deleted = 0 ORDER BY w.name, r.person""").fetchall()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["wine", "winery", "year", "type", "grape", "added_by", "added_at",
                         "person", "verdict", "note", "rated_at"])
        labels = {"love": "Loved it", "fine": "It's fine", "skip": "Not for me"}
        for r in rows:
            r = list(r)
            r[8] = labels.get(r[8], r[8] or "")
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
        "name": {"type": "string", "description": "Wine name as printed, or empty"},
        "winery": {"type": "string", "description": "Producer or winery, or empty"},
        "year": {"type": "string", "description": "Vintage year, or empty (NV if non-vintage)"},
        "type": {"type": "string", "enum": ["Red", "White", "Rosé", "Sparkling", "Dessert", "Other", ""]},
        "grape": {"type": "string", "description": "Grape variety or blend, or empty"},
    },
    "required": ["name", "winery", "year", "type", "grape"],
    "additionalProperties": False,
}

LABEL_PROMPT = (
    "This is a photo of a wine bottle label. Read what is printed on it and fill in the "
    "fields. Use only what you can see or confidently infer from the label (for example, "
    "a Chianti is Sangiovese and red). Leave a field empty rather than guess."
)


def label_reading_enabled():
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def read_label(data_url, client=None):
    """Send the label photo to Claude and return the parsed fields."""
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
                {"type": "text", "text": LABEL_PROMPT},
            ],
        }],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("Claude couldn't read this label")
    text = next((b.text for b in response.content if b.type == "text"), "")
    data = json.loads(text)
    return {f: clean_text(data.get(f), 20 if f == "year" else 200) for f in WINE_FIELDS}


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
                                    "people": self.store.people()})
        if path == "/api/export.csv":
            name = f"wine-list-{datetime.now():%Y-%m-%d}.csv"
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
                return self._send(200, read_label(body.get("image")))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:  # network, auth, refusal: the user can still type it in
                log.warning("label reading failed: %s", e)
                return self._send(502, {"error": "couldn't read the label, please type it in"})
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
