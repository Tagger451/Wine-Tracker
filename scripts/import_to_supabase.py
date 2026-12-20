#!/usr/bin/env python3
"""Copy the old home-server list (data/wine.db and data/photos) into Supabase.

Run it once, on the machine that has the old data, from the repository folder:

    python3 scripts/import_to_supabase.py

It reads the Supabase address from web/config.js and asks for the project's
secret key (Supabase > Project Settings > API Keys > Secret keys). The key is
only used for this run: it isn't printed or saved anywhere.

Running it again is safe: bottles and ratings are matched by their id, so
nothing is doubled. Old names that aren't in the family table are listed so
you can match them up (for example "Josh" -> "Joshua").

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


def config_url(config_js=ROOT / "web" / "config.js"):
    """The supabaseUrl from web/config.js, or ''."""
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


class Supabase:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    def _headers(self, extra=None):
        h = {"apikey": self.key}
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
            raise RuntimeError(f"{method} {path.split('?')[0]} failed ({e.code}): {detail}") from None
        return json.loads(raw) if raw else None

    def upsert(self, table, rows, on_conflict):
        for start in range(0, len(rows), 200):
            self.request("POST", f"/rest/v1/{table}?on_conflict={on_conflict}", rows[start:start + 200],
                         {"Prefer": "resolution=merge-duplicates,return=minimal"})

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
        sys.exit("Fill in supabaseUrl in web/config.js first (or pass --url).")
    rename = dict(r.split("=", 1) for r in args.rename if "=" in r)

    wines, ratings = read_old(db_path)
    ids = {w["id"] for w in wines if ID_RE.match(w["id"] or "")}
    ratings = [r for r in ratings if r["wine_id"] in ids]
    photos = [w for w in wines if w.get("photo")]
    print(f"Found {len(ids)} bottles, {len(ratings)} ratings and {len(photos)} label photos in {db_path}.")

    key = key or os.environ.get("SUPABASE_SECRET_KEY") or getpass.getpass(
        "Paste the Supabase secret key (it won't show as you paste): ").strip()
    sb = Supabase(args.url, key)
    family = {f["name"] for f in sb.request("GET", "/rest/v1/family?select=name")}
    if not family:
        print("Note: the family table is empty. Add everyone first so their old ratings stay theirs.")
    old_names = {text(r.get("person"), 40) for r in ratings} | {text(w.get("added_by"), 40) for w in wines}
    rename = match_names({n for n in old_names if n}, family, rename, ask and not args.dry_run)
    for old, new in sorted(rename.items()):
        print(f"  {old} -> {new}")

    bottles = [bottle_row(w, rename) for w in wines if w["id"] in ids]
    rows = {b["id"]: b for b in bottles}
    uploaded = 0
    for w in photos:
        if w["id"] not in ids:
            continue
        src = data_dir / "photos" / Path(w["photo"]).name
        ext = src.suffix.lower()
        if not src.exists() or ext not in CONTENT_TYPES:
            print(f"  photo missing for {w.get('name') or w['id']}: {src.name}")
            continue
        path = f"{w['id']}{'.jpg' if ext == '.jpeg' else ext}"
        rows[w["id"]]["photo"] = path
        if not args.dry_run:
            raw = src.read_bytes()
            sb.upload(path, strip_jpeg_metadata(raw) if ext in (".jpg", ".jpeg") else raw, CONTENT_TYPES[ext])
        uploaded += 1

    rating_rows = [rating_row(r, rename) for r in ratings]
    rating_rows = [r for r in rating_rows if r["person"] and (r["score"] or r["note"])]
    if args.dry_run:
        print(f"Dry run: would copy {len(bottles)} bottles, {len(rating_rows)} ratings and {uploaded} photos.")
        return 0
    sb.upsert("bottles", bottles, "id")
    sb.upsert("ratings", rating_rows, "bottle_id,person")
    print(f"Copied {len(bottles)} bottles, {len(rating_rows)} ratings and {uploaded} photos to Supabase.")
    strangers = sorted({r["person"] for r in rating_rows} - family)
    if strangers:
        print("These names have ratings but aren't in the family table, so nobody can change them: "
              + ", ".join(strangers) + ". Add them to the family table, or run again with --rename.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
