"""Tests for scripts/import_to_supabase.py.

The pure parts run anywhere:   python3 -m unittest tests/test_import.py
The full copy needs a local Supabase (`supabase start`) and the env vars
SUPABASE_URL and SUPABASE_SECRET_KEY; it wipes the local bottles and ratings.
"""

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("importer", ROOT / "scripts" / "import_to_supabase.py")
importer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(importer)

# The tables as the home server (server/app.py) made them.
OLD_SCHEMA = """
CREATE TABLE wines (
    id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', winery TEXT NOT NULL DEFAULT '',
    year TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT '', grape TEXT NOT NULL DEFAULT '',
    price TEXT NOT NULL DEFAULT '', price_source TEXT NOT NULL DEFAULT '',
    price_url TEXT NOT NULL DEFAULT '', price_checked_at TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'wine', age TEXT NOT NULL DEFAULT '', abv TEXT NOT NULL DEFAULT '',
    photo TEXT NOT NULL DEFAULT '', added_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0, rev INTEGER NOT NULL);
CREATE TABLE ratings (
    wine_id TEXT NOT NULL, person TEXT NOT NULL, verdict TEXT NOT NULL DEFAULT '',
    score INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
    rev INTEGER NOT NULL, PRIMARY KEY (wine_id, person));
"""

MARKER = b"GPS-51.50N-0.12W"


def jpeg_with_exif():
    """A tiny real JPEG with an EXIF segment holding a fake GPS marker."""
    base = bytes.fromhex(
        "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912130f"
        "141d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432ffc0000b080001000101"
        "011100ffc4001f0000010501010101010100000000000000000102030405060708090a0bffc400b5100002010303020403"
        "050504040000017d01020300041105122131410613516107227114328191a1082342b1c11552d1f02433627282090a1617"
        "18191a25262728292a3435363738393a434445464748494a535455565758595a636465666768696a737475767778797a83"
        "8485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7"
        "d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9faffda0008010100003f00fbd3ffd9")
    exif = b"Exif\x00\x00" + MARKER * 3
    return base[:2] + b"\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif + base[2:]


def make_old_data(folder):
    data = Path(folder)
    (data / "photos").mkdir(parents=True)
    db = sqlite3.connect(data / "wine.db")
    db.executescript(OLD_SCHEMA)
    rows = [
        # id, name, winery, year, type, grape, price, price_source, price_url, checked, category, age, abv, photo, added_by, deleted
        ("w1", "Rioja Reserva", "Marqués de Cáceres", "2018", "Red", "Tempranillo", "21.50", "Josh paid", "", "2026-12-01T10:00:00.000Z", "wine", "", "", "/photos/w1.jpg", "Josh", 0),
        ("w2", "Eagle Rare", "Buffalo Trace", "", "Bourbon", "", "39.99", "Total Wine", "https://www.totalwine.com/p/1", "2026-12-02T10:00:00.000Z", "spirit", "10 Year", "45", "", "Mom", 0),
        ("w3", "Gone", "", "", "", "", "", "", "", "", "wine", "", "", "", "Josh", 1),
    ]
    for i, r in enumerate(rows):
        db.execute("INSERT INTO wines(id,name,winery,year,type,grape,price,price_source,price_url,price_checked_at,"
                   "category,age,abv,photo,added_by,deleted,created_at,updated_at,rev) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (*r, f"2026-12-0{i + 1}T09:00:00.000Z", f"2026-12-0{i + 1}T09:30:00.000Z", i + 1))
    ratings = [("w1", "Josh", "love", 9, "great with steak"), ("w1", "Mom", "fine", 0, ""),  # old verdict-only
               ("w2", "Mom", "", 2, "too hot"), ("w3", "Josh", "love", 9, "")]
    for i, r in enumerate(ratings):
        db.execute("INSERT INTO ratings(wine_id,person,verdict,score,note,updated_at,rev) VALUES(?,?,?,?,?,?,?)",
                   (*r, "2026-12-05T12:00:00.000Z", 10 + i))
    db.commit()
    db.close()
    (data / "photos" / "w1.jpg").write_bytes(jpeg_with_exif())
    return data


class PureParts(unittest.TestCase):
    def test_exif_is_stripped_and_image_kept(self):
        raw = jpeg_with_exif()
        clean = importer.strip_jpeg_metadata(raw)
        self.assertIn(MARKER, raw)
        self.assertNotIn(MARKER, clean)
        self.assertTrue(clean.startswith(b"\xff\xd8\xff\xe0"))  # JFIF header kept
        self.assertTrue(clean.endswith(b"\xff\xd9"))
        self.assertEqual(importer.strip_jpeg_metadata(b"not a jpeg"), b"not a jpeg")

    def test_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            wines, ratings = importer.read_old(make_old_data(tmp) / "wine.db")
        self.assertEqual([w["id"] for w in wines], ["w1", "w2"])  # deleted one left out
        rename = {"Josh": "Joshua"}
        b = importer.bottle_row(wines[0], rename)
        self.assertEqual((b["added_by"], b["price_source"], b["price"]), ("Joshua", "Joshua paid", "21.50"))
        self.assertEqual(importer.bottle_row(wines[1], rename)["price_source"], "Total Wine")
        by = {(r["wine_id"], r["person"]): importer.rating_row(r, rename) for r in ratings}
        self.assertEqual(by[("w1", "Josh")]["person"], "Joshua")
        self.assertEqual(by[("w1", "Mom")]["score"], 6)  # "It's fine" from before scores

    def test_match_names_ignores_case(self):
        self.assertEqual(importer.match_names({"mom", "Josh"}, {"Mom", "Joshua"}, {}, ask=False), {"mom": "Mom"})

    def test_config_url(self):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write('window.WINE_CONFIG = {\n  supabaseUrl: "https://abc.supabase.co/",\n  supabaseKey: "x",\n};')
        self.assertEqual(importer.config_url(f.name), "https://abc.supabase.co")
        os.unlink(f.name)


@unittest.skipUnless(os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SECRET_KEY"),
                     "needs a local Supabase")
class FullCopy(unittest.TestCase):
    url = os.environ.get("SUPABASE_URL", "")
    key = os.environ.get("SUPABASE_SECRET_KEY", "")

    def api(self, method, path, body=None):
        return importer.Supabase(self.url, self.key).request(method, path, body,
                                                            {"Prefer": "return=representation"})

    def setUp(self):
        self.api("DELETE", "/rest/v1/ratings?bottle_id=neq.x")
        self.api("DELETE", "/rest/v1/bottles?id=neq.x")
        self.api("DELETE", "/rest/v1/family?email=neq.x")
        self.api("POST", "/rest/v1/family", [{"email": "josh@example.com", "name": "Joshua"},
                                             {"email": "mom@example.com", "name": "Mom"}])

    def test_copy_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = make_old_data(tmp)
            args = ["--data", str(data), "--url", self.url, "--rename", "Josh=Joshua"]
            for _ in range(2):  # running it again changes nothing
                self.assertEqual(importer.main(args, key=self.key, ask=False), 0)
                # An edit made in the new app between the two runs must survive the second one.
                self.api("PATCH", "/rest/v1/bottles?id=eq.w2", {"name": "Eagle Rare 10"})
        bottles = {b["id"]: b for b in self.api("GET", "/rest/v1/bottles?select=*")}
        self.assertEqual(sorted(bottles), ["w1", "w2"])
        self.assertEqual(bottles["w2"]["name"], "Eagle Rare 10")
        self.assertEqual(bottles["w1"]["added_by"], "Joshua")
        self.assertEqual(bottles["w1"]["photo"], "w1.jpg")
        self.assertEqual(bottles["w1"]["price_source"], "Joshua paid")
        self.assertTrue(bottles["w1"]["created_at"].startswith("2026-12-01T09:00:00"))
        self.assertEqual((bottles["w2"]["category"], bottles["w2"]["age"], bottles["w2"]["abv"]), ("spirit", "10 Year", "45"))
        ratings = sorted((r["bottle_id"], r["person"], r["score"], r["note"])
                         for r in self.api("GET", "/rest/v1/ratings?select=*"))
        self.assertEqual(ratings, [("w1", "Joshua", 9, "great with steak"), ("w1", "Mom", 6, ""), ("w2", "Mom", 2, "too hot")])
        req = urllib.request.Request(f"{self.url}/storage/v1/object/labels/w1.jpg", headers={"apikey": self.key})
        photo = urllib.request.urlopen(req).read()
        self.assertTrue(photo.startswith(b"\xff\xd8"))
        self.assertNotIn(MARKER, photo)

    def test_two_old_names_for_one_person(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = make_old_data(tmp)
            db = sqlite3.connect(data / "wine.db")
            db.execute("INSERT INTO ratings(wine_id,person,verdict,score,note,updated_at,rev) "
                       "VALUES('w1','Joshua','fine',7,'changed my mind','2026-12-06T12:00:00.000Z',20)")
            db.commit()
            db.close()
            importer.main(["--data", str(data), "--url", self.url, "--rename", "Josh=Joshua"], key=self.key, ask=False)
        rows = self.api("GET", "/rest/v1/ratings?select=score,note&bottle_id=eq.w1&person=eq.Joshua")
        self.assertEqual(rows, [{"score": 7, "note": "changed my mind"}])

    def test_saying_no_copies_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = make_old_data(tmp)
            with mock.patch("builtins.input", side_effect=["joshua", "n"]):
                importer.main(["--data", str(data), "--url", self.url], key=self.key)
        self.assertEqual(self.api("GET", "/rest/v1/bottles?select=id"), [])

    def test_dry_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = make_old_data(tmp)
            importer.main(["--data", str(data), "--url", self.url, "--dry-run"], key=self.key, ask=False)
        self.assertEqual(self.api("GET", "/rest/v1/bottles?select=id"), [])


if __name__ == "__main__":
    unittest.main()
