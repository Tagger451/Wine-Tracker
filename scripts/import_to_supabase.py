#!/usr/bin/env python3
"""Copy the old home-server list (data/wine.db and data/photos) into Supabase.

Run it on the machine that has the old data (README.md has the exact steps):

    python3 scripts/import_to_supabase.py --data ~/Wine-Tracker/data

It reads the Supabase address from web/wine/config.js and asks for the project's
secret key (Supabase > Project Settings > API Keys > Secret keys). The key is
only used for this run: it isn't printed or saved anywhere.

It shows what it found and asks before it copies anything. It only ever adds:
the old data isn't changed, and a bottle or rating that's already in the new
list (matched by id) is left as it is there. So it's safe to run again.

Options:
    --data DIR      where wine.db and photos/ are (default: ./data)
    --dry-run       show what would be copied, change nothing
    --rename A=B    treat old name A as family name B (can repeat)

Only the Python standard library is needed.
"""

import argparse
import getpass
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUCKET = "labels"
MID_SCORE = {"skip": 3, "fine": 6, "love": 9}  # ratings from before 1-10 scores
PRICE_RE = re.compile(r"^\d{1,5}\.\d{2}$")
ABV_RE = re.compile(r"^(\d{1,2}(\.\d)?|100)$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CONTENT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}


def config_url(config_js=ROOT / "web" / "wine" / "config.js"):
    """The supabaseUrl from web/wine/config.js, or ''."""
    try:
        m = re.search(r'supabaseUrl:\s*"([^"]*)"', Path(config_js).read_text())
    except OSError:
        return ""
    return m.group(1).rstrip("/") if m else ""


def strip_jpeg_metadata(data):
    """Drop EXIF/XMP (APP1) and comment segments from a JPEG, keeping the image.

    The old app already redrew photos on the phone, so they shouldn't carry any,
    but this makes sure no GPS location leaves the house."""
    if data[:2] != b"\xff\xd8":
        return data
    out, i = bytearray(b"\xff\xd8"), 2
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker = data[i + 1]
        if marker == 0xDA:  # start of scan: the rest is image data
            break
        length = int.from_bytes(data[i + 2:i + 4], "big")
        segment = data[i:i + 2 + length]
        if marker not in (0xE1, 0xED, 0xFE):  # drop EXIF/XMP, Photoshop/IPTC and comments
            out += segment
        i += 2 + length
    out += data[i:]
    return bytes(out)


class ApiError(Exception):
    def __init__(self, message, code=0):
        super().__init__(message)
        self.code = code


class Supabase:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    def _headers(self, extra=None):
        h = {"apikey": self.key, "User-Agent": "wine-list-import"}
        if self.key.startswith("eyJ"):  # an older service_role key is a JWT
            h["Authorization"] = f"Bearer {self.key}"
        h.update(extra or {})
        return h

    def request(self, method, path, body=None, headers=None):
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        h = self._headers(headers)
        if body is not None and not isinstance(body, bytes):
            h.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                raw = res.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise ApiError(f"{method} {path.split('?')[0]} failed ({e.code}): {detail}", e.code) from None
        except urllib.error.URLError as e:
            raise ApiError(f"Can't reach {self.url}: {e.reason}") from None
        return json.loads(raw) if raw else None

    def get_all(self, path):
        """Every row, a page at a time (Supabase returns at most 1000 at once)."""
        rows, page = [], None
        while page is None or len(page) == 1000:
            page = self.request("GET", f"/rest/v1/{path}&limit=1000&offset={len(rows)}")
            rows += page
        return rows

    def add(self, table, rows, on_conflict):
        """Insert rows, leaving any that already exist alone."""
        for start in range(0, len(rows), 200):
            self.request("POST", f"/rest/v1/{table}?on_conflict={on_conflict}", rows[start:start + 200],
                         {"Prefer": "resolution=ignore-duplicates,return=minimal"})

    def upload(self, path, data, content_type):
        self.request("POST", f"/storage/v1/object/{BUCKET}/{urllib.parse.quote(path)}", data,
                     {"Content-Type": content_type, "x-upsert": "true"})


def read_old(db_path):
    # Work on a copy (with its write-ahead log, if any), so the original is never
    # touched and file permissions from the old Docker setup don't get in the way.
    tmp = tempfile.mkdtemp()
    for suffix in ("", "-wal"):
        src = Path(f"{db_path}{suffix}")
        if src.exists():
            shutil.copyfile(src, Path(tmp) / f"wine.db{suffix}")
    db = sqlite3.connect(Path(tmp) / "wine.db")
    db.row_factory = sqlite3.Row
    cols = {r["name"] for r in db.execute("PRAGMA table_info(wines)")}
    wines = [dict(r) for r in db.execute("SELECT * FROM wines WHERE deleted = 0 ORDER BY created_at")]
    rcols = {r["name"] for r in db.execute("PRAGMA table_info(ratings)")}
    ratings = [dict(r) for r in db.execute("SELECT * FROM ratings")]
    db.close()
    shutil.rmtree(tmp, ignore_errors=True)
    for w in wines:  # columns an older version of the app didn't have
        for c in ("category", "age", "abv", "price", "price_source", "price_url", "price_checked_at"):
            if c not in cols:
                w[c] = "wine" if c == "category" else ""
    for r in ratings:
        if "score" not in rcols:
            r["score"] = 0
    return wines, ratings


def text(v, limit=200):
    return ("" if v is None else str(v)).strip()[:limit]


def renamed_source(source, rename):
    """'Josh paid' -> 'Joshua paid' when Josh is renamed; any other source as it is."""
    who = source.removesuffix(" paid")
    return f"{rename[who]} paid" if source.endswith(" paid") and who in rename else source


def bottle_row(w, rename):
    price = text(w.get("price"), 20)
    abv = text(w.get("abv"), 10)
    url = text(w.get("price_url"), 500)
    who = text(w.get("added_by"), 40)
    return {
        "id": w["id"],
        "category": "spirit" if w.get("category") == "spirit" else "wine",
        "name": text(w.get("name")), "winery": text(w.get("winery")), "year": text(w.get("year"), 20),
        "type": text(w.get("type")), "grape": text(w.get("grape")), "age": text(w.get("age"), 40),
        "abv": abv if ABV_RE.match(abv) else "",
        "price": price if PRICE_RE.match(price) else "",
        "price_source": renamed_source(text(w.get("price_source"), 80), rename),
        "price_url": url if url.startswith(("https://", "http://")) else "",
        "price_checked_at": text(w.get("price_checked_at"), 40) or None,
        "photo": "",
        "added_by": rename.get(who, who),
        "created_at": w.get("created_at") or None,
        "updated_at": w.get("updated_at") or w.get("created_at") or None,
    }


def rating_row(r, rename):
    score = int(r.get("score") or 0) or MID_SCORE.get(r.get("verdict") or "", 0)
    person = text(r.get("person"), 40)
    return {
        "bottle_id": r["wine_id"],
        "person": rename.get(person, person),
        "score": max(0, min(10, score)),
        "note": text(r.get("note"), 500),
        "updated_at": r.get("updated_at") or None,
    }


def match_names(old_names, family_names, rename, ask):
    """Old names not on the family list: ask which family member each one is."""
    by_lower = {n.lower(): n for n in family_names}
    for old in sorted(old_names):
        if old in rename or old in family_names:
            continue
        if old.lower() in by_lower:
            rename[old] = by_lower[old.lower()]
            continue
        if ask:
            answer = input(f'  "{old}" isn\'t in the family table. Who is it? '
                           f'({", ".join(sorted(family_names)) or "no names yet"}; Enter keeps "{old}"): ').strip()
            if answer:
                rename[old] = by_lower.get(answer.lower(), answer)
    return rename


def main(argv=None, key=None, ask=True):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--data", default=str(ROOT / "data"))
    p.add_argument("--url", default=os.environ.get("SUPABASE_URL") or config_url())
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--rename", action="append", default=[], metavar="OLD=NEW")
    args = p.parse_args(argv)

    data_dir = Path(args.data).expanduser()
    db_path = data_dir / "wine.db"
    if not db_path.exists():
        sys.exit(f"Can't find {db_path}. Run this from the Wine-Tracker folder, or pass --data.")
    if not args.url:
        sys.exit("Fill in supabaseUrl in web/wine/config.js first (or pass --url).")
    rename = dict(r.split("=", 1) for r in args.rename if "=" in r)

    wines, ratings = read_old(db_path)
    wines = [w for w in wines if ID_RE.match(w["id"] or "")]
    ids = {w["id"] for w in wines}
    ratings = [r for r in ratings if r["wine_id"] in ids]
    print(f"Found {len(wines)} bottles, {len(ratings)} ratings and "
          f"{sum(1 for w in wines if w.get('photo'))} label photos in {db_path}.")

    key = key or os.environ.get("SUPABASE_SECRET_KEY") or getpass.getpass(
        "Paste the Supabase secret key (it won't show as you paste): ").strip()
    if key.startswith("sb_publishable_"):
        sys.exit("That's the publishable key. The import needs a secret key (it starts with sb_secret_).")
    sb = Supabase(args.url, key)
    try:
        return copy(sb, data_dir, wines, ratings, rename, args.dry_run, ask)
    except ApiError as e:
        hint = {401: "\nCheck that you pasted the whole secret key (it starts with sb_secret_).",
                403: "\nThe Deploy Supabase workflow has to run on main first: it lets the secret key "
                     "write to the list."}.get(e.code, "")
        sys.exit(f"{e}{hint}\nIt's safe to run this again.")


def copy(sb, data_dir, wines, ratings, rename, dry_run, ask):
    family = {f["name"] for f in sb.get_all("family?select=name&order=name")}
    if not family:
        sys.exit("The family table is empty. Add everyone there first, so their old ratings stay theirs.")
    already = {b["id"] for b in sb.get_all("bottles?select=id&order=id")}
    rated = {(r["bottle_id"], r["person"])
             for r in sb.get_all("ratings?select=bottle_id,person&order=bottle_id,person")}

    old_names = {text(r.get("person"), 40) for r in ratings} | {text(w.get("added_by"), 40) for w in wines}
    rename = match_names({n for n in old_names if n}, family, rename, ask and not dry_run)
    for old, new in sorted(rename.items()):
        print(f"  {old} -> {new}")

    # One rating per person and bottle: if two old names are the same person, the newest wins.
    newest = {}
    for r in sorted(ratings, key=lambda r: r.get("updated_at") or ""):
        row = rating_row(r, rename)
        if row["person"] and (row["score"] or row["note"]):
            newest[row["bottle_id"], row["person"]] = row
    new_ratings = [row for k, row in newest.items() if k not in rated]
    new_wines = [w for w in wines if w["id"] not in already]

    bottles, photos = [], []
    for w in new_wines:
        row = bottle_row(w, rename)
        label = " ".join(x for x in (row["year"], row["name"] or row["winery"] or "(no name)") if x)
        if w.get("photo"):
            src = data_dir / "photos" / Path(w["photo"]).name
            ext = src.suffix.lower()
            if src.exists() and ext in CONTENT_TYPES:
                row["photo"] = f"{w['id']}{'.jpg' if ext == '.jpeg' else ext}"
                photos.append((src, row["photo"], CONTENT_TYPES[ext]))
            else:
                label += "  (its photo is missing, so it's copied without one)"
        bottles.append(row)
        print(f"  + {label}")
    if len(new_wines) < len(wines):
        print(f"{len(wines) - len(new_wines)} bottles are already in the new list and stay as they are there.")

    total = f"{len(bottles)} bottles, {len(new_ratings)} ratings and {len(photos)} photos"
    if dry_run:
        print(f"Dry run: would copy {total}.")
        return 0
    if not bottles and not new_ratings:
        print("Nothing new to copy.")
        return 0
    if ask and input(f"Copy {total}? (y/n): ").strip().lower() not in ("y", "yes"):
        print("Nothing was copied.")
        return 0

    # Photos first: if something fails partway, the bottles aren't in yet and a new run redoes them.
    for src, path, content_type in photos:
        raw = src.read_bytes()
        sb.upload(path, strip_jpeg_metadata(raw) if content_type == "image/jpeg" else raw, content_type)
    sb.add("bottles", bottles, "id")
    sb.add("ratings", new_ratings, "bottle_id,person")
    print(f"Copied {total} to Supabase.")
    strangers = sorted({r["person"] for r in new_ratings} - family)
    if strangers:
        print("These names have ratings but aren't in the family table, so nobody can change them: "
              + ", ".join(strangers) + ". Adding them to the family table with the same name fixes that.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
