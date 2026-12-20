"""Server tests: run with `python -m unittest discover -s tests`."""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import app  # noqa: E402

TINY_JPEG = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP////////////////////////////////////////////////////////////////////////////////////8AAAsIAAEAAQEBEQD/xAAUAAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAA/AH//2Q=="


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.store = app.Store(d / "wine.db", d / "photos", d / "backups")

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def wine(self, **kw):
        base = {"id": "w1", "name": "Chianti", "winery": "Ruffino", "year": "2021",
                "type": "Red", "grape": "Sangiovese", "added_by": "josh",
                "updated_at": "2026-12-01T10:00:00.000Z"}
        base.update(kw)
        return base

    def test_sync_round_trip_and_since(self):
        out = self.store.sync(0, [self.wine()], [
            {"wine_id": "w1", "person": "josh", "verdict": "love", "note": "nice",
             "updated_at": "2026-12-01T10:00:01.000Z"}])
        self.assertEqual(out["applied"], 2)
        self.assertEqual(len(out["wines"]), 1)
        self.assertEqual(out["ratings"][0]["person"], "Josh")  # names normalized
        again = self.store.sync(out["rev"], [], [])
        self.assertEqual(again["wines"], [])
        self.assertEqual(again["ratings"], [])

    def test_last_write_wins(self):
        self.store.sync(0, [self.wine(name="New", updated_at="2026-12-02T00:00:00.000Z")], [])
        out = self.store.sync(0, [self.wine(name="Old", updated_at="2026-12-01T00:00:00.000Z")], [])
        self.assertEqual(out["applied"], 0)
        self.assertEqual(out["wines"][0]["name"], "New")

    def test_two_people_rate_same_wine(self):
        self.store.sync(0, [self.wine()], [
            {"wine_id": "w1", "person": "Josh", "verdict": "love", "updated_at": "2026-12-01T10:00:00.000Z"},
            {"wine_id": "w1", "person": " mom ", "verdict": "skip", "updated_at": "2026-12-01T10:00:00.000Z"}])
        rows = self.store.db.execute("SELECT person, verdict FROM ratings ORDER BY person").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("Josh", "love"), ("Mom", "skip")])
        self.assertEqual(self.store.people(), ["Josh", "Mom"])

    def test_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            self.store.sync(0, [self.wine(id="../etc")], [])
        with self.assertRaises(ValueError):
            self.store.sync(0, [], [{"wine_id": "w1", "person": "a", "verdict": "meh"}])

    def test_photo_saved(self):
        out = self.store.sync(0, [self.wine(photo_data=TINY_JPEG)], [])
        self.assertEqual(out["wines"][0]["photo"], "/photos/w1.jpg")
        self.assertTrue((self.store.photo_dir / "w1.jpg").exists())

    def test_delete_hides_from_csv(self):
        self.store.sync(0, [self.wine()], [])
        self.assertIn("Chianti", self.store.export_csv())
        self.store.sync(0, [self.wine(deleted=1, updated_at="2026-12-03T00:00:00.000Z")], [])
        self.assertNotIn("Chianti", self.store.export_csv())

    def test_csv_labels(self):
        self.store.sync(0, [self.wine()], [
            {"wine_id": "w1", "person": "Josh", "verdict": "fine", "note": "ok, with pizza",
             "updated_at": "2026-12-01T10:00:00.000Z"}])
        csv_text = self.store.export_csv()
        self.assertIn("It's fine", csv_text)
        self.assertIn('"ok, with pizza"', csv_text)

    def test_backup_keeps_fourteen(self):
        self.store.sync(0, [self.wine()], [])
        for day in range(1, 21):
            self.store.backup(datetime(2026, 11, day))
        backups = sorted(p.name for p in self.store.backup_dir.glob("wine-*.db"))
        self.assertEqual(len(backups), app.BACKUP_KEEP)
        self.assertEqual(backups[0], "wine-2026-11-07.db")


class FakeClient:
    def __init__(self, payload, stop_reason="end_turn"):
        self.calls = []
        outer = self

        class Messages:
            def create(self, **kw):
                outer.calls.append(kw)
                return SimpleNamespace(stop_reason=stop_reason,
                                       content=[SimpleNamespace(type="text", text=json.dumps(payload))])

        self.beta = SimpleNamespace(messages=Messages())


class LabelTests(unittest.TestCase):
    def test_read_label_parses_fields(self):
        client = FakeClient({"name": "Tignanello", "winery": "Antinori", "year": "2019",
                             "type": "Red", "grape": "Sangiovese blend"})
        out = app.read_label(TINY_JPEG, client=client)
        self.assertEqual(out["winery"], "Antinori")
        call = client.calls[0]
        self.assertEqual(call["model"], app.LABEL_MODEL)
        self.assertEqual(call["messages"][0]["content"][0]["source"]["media_type"], "image/jpeg")
        self.assertEqual(call["output_config"]["format"]["type"], "json_schema")

    def test_label_box_returned_and_clamped(self):
        box = {"left": 300, "top": 250, "right": 1000, "bottom": 1300}
        client = FakeClient({"name": "X", "winery": "", "year": "", "type": "", "grape": "",
                             "label_box": box})
        out = app.read_label(TINY_JPEG, client=client, width=900, height=1200)
        self.assertEqual(out["label_box"], {"left": 300, "top": 250, "right": 900, "bottom": 1200})
        self.assertIn("900x1200", client.calls[0]["messages"][0]["content"][1]["text"])

    def test_no_label_box(self):
        for box in ({"left": 0, "top": 0, "right": 0, "bottom": 0}, None,
                    {"left": 0, "top": 0, "right": 900, "bottom": 1200}):
            client = FakeClient({"name": "X", "label_box": box})
            self.assertIsNone(app.read_label(TINY_JPEG, client=client, width=900, height=1200)["label_box"])

    def test_refusal_raises(self):
        with self.assertRaises(RuntimeError):
            app.read_label(TINY_JPEG, client=FakeClient({}, stop_reason="refusal"))

    def test_bad_image(self):
        with self.assertRaises(ValueError):
            app.read_label("not an image", client=FakeClient({}))


class SearchClient:
    """Answers each price search with the next reply in `replies` (dicts become JSON)."""

    def __init__(self, *replies):
        self.calls = []
        self.replies = list(replies)
        outer = self

        class Messages:
            def create(self, **kw):
                outer.calls.append(kw)
                reply = outer.replies.pop(0)
                if isinstance(reply, SimpleNamespace):
                    return reply
                text = reply if isinstance(reply, str) else json.dumps(reply)
                return SimpleNamespace(stop_reason="end_turn",
                                       content=[SimpleNamespace(type="text", text=text)])

        self.beta = SimpleNamespace(messages=Messages())


WINE = {"name": "Chianti Classico", "winery": "Ruffino", "year": "2021", "type": "Red"}


class PriceTests(unittest.TestCase):
    def test_total_wine_first(self):
        client = SearchClient({"found": True, "price": "$18.99", "store": "Total Wine & More",
                               "url": "https://www.totalwine.com/wine/red/p/123"})
        out = app.look_up_price(WINE, client=client)
        self.assertEqual(out["price"], "18.99")
        self.assertEqual(out["price_source"], "Total Wine")
        self.assertEqual(out["price_url"], "https://www.totalwine.com/wine/red/p/123")
        self.assertEqual(len(client.calls), 1)
        tool = client.calls[0]["tools"][0]
        self.assertEqual(tool["type"], "web_search_20260318")
        self.assertEqual(tool["allowed_domains"], ["totalwine.com"])
        self.assertIn("Ruffino", client.calls[0]["messages"][0]["content"])

    def test_falls_back_to_another_store(self):
        client = SearchClient({"found": False},
                              'Here it is:\n```json\n{"found": true, "price": "21.5", '
                              '"store": "Wine.com", "url": "https://www.wine.com/product/x"}\n```')
        out = app.look_up_price(WINE, client=client)
        self.assertEqual(out["price"], "21.50")
        self.assertEqual(out["price_source"], "Wine.com")
        self.assertEqual(len(client.calls), 2)
        self.assertNotIn("allowed_domains", client.calls[1]["tools"][0])

    def test_store_name_from_url_when_missing(self):
        client = SearchClient({"found": False},
                              {"found": True, "price": "30", "url": "https://www.klwines.com/p/1"})
        self.assertEqual(app.look_up_price(WINE, client=client)["price_source"], "klwines.com")

    def test_nothing_found(self):
        client = SearchClient({"found": False}, {"found": True, "price": "about twenty"})
        self.assertIsNone(app.look_up_price(WINE, client=client))

    def test_resumes_paused_search(self):
        paused = SimpleNamespace(stop_reason="pause_turn", content=[])
        client = SearchClient(paused, {"found": True, "price": "12.99",
                                       "url": "https://www.totalwine.com/p/9"})
        self.assertEqual(app.look_up_price(WINE, client=client)["price"], "12.99")
        self.assertEqual(len(client.calls[1]["messages"]), 2)

    def test_needs_a_name(self):
        with self.assertRaises(ValueError):
            app.look_up_price({"year": "2020"}, client=SearchClient())

    def test_clean_price(self):
        self.assertEqual(app.clean_price("$1,299.5"), "1299.50")
        self.assertEqual(app.clean_price(9), "9.00")
        self.assertEqual(app.clean_price("free"), "")
        self.assertEqual(app.clean_price("-3"), "")


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def store(self):
        return app.Store(self.d / "wine.db", self.d / "photos", self.d / "backups")

    def test_score_sets_the_group(self):
        store = self.store()
        wine = {"id": "s1", "name": "Rioja", "updated_at": "2026-12-01T00:00:00.000Z"}
        cases = [(1, "skip"), (4, "skip"), (5, "fine"), (7, "fine"), (8, "love"), (10, "love")]
        for i, (score, verdict) in enumerate(cases):
            out = store.sync(0, [wine], [{"wine_id": "s1", "person": "Josh", "score": score,
                                          "verdict": "love",  # the score wins
                                          "updated_at": f"2026-12-02T00:00:0{i}.000Z"}])
            r = out["ratings"][0]
            self.assertEqual((r["score"], r["verdict"]), (score, verdict))
        store.db.close()

    def test_verdict_only_gets_middle_score_and_clearing_works(self):
        store = self.store()
        out = store.sync(0, [], [{"wine_id": "s1", "person": "Mom", "verdict": "fine",
                                  "updated_at": "2026-12-01T00:00:00.000Z"}])
        self.assertEqual(out["ratings"][0]["score"], 6)
        out = store.sync(0, [], [{"wine_id": "s1", "person": "Mom", "score": 0, "verdict": "",
                                  "updated_at": "2026-12-01T00:00:01.000Z"}])
        self.assertEqual((out["ratings"][0]["score"], out["ratings"][0]["verdict"]), (0, ""))
        store.db.close()

    def test_bad_scores_rejected(self):
        store = self.store()
        for bad in (11, -1, "ten"):
            with self.assertRaises(ValueError):
                store.sync(0, [], [{"wine_id": "s1", "person": "Josh", "score": bad}])
        store.db.close()

    def test_old_ratings_carry_over(self):
        import sqlite3
        path = self.d / "wine.db"
        old = sqlite3.connect(path)
        old.executescript("""CREATE TABLE ratings (wine_id TEXT NOT NULL, person TEXT NOT NULL,
            verdict TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
            rev INTEGER NOT NULL, PRIMARY KEY (wine_id, person));
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta VALUES('rev', '3');
            INSERT INTO ratings VALUES('w1', 'Josh', 'love', 'yum', 'x', 1);
            INSERT INTO ratings VALUES('w1', 'Mom', 'skip', '', 'x', 2);
            INSERT INTO ratings VALUES('w2', 'Josh', 'fine', '', 'x', 3);
            INSERT INTO ratings VALUES('w3', 'Josh', '', 'no verdict', 'x', 3);""")
        old.commit()
        old.close()
        store = app.Store(path, self.d / "photos", self.d / "backups")
        out = store.sync(3, [], [])  # a phone that was up to date before the upgrade
        got = {(r["wine_id"], r["person"]): r["score"] for r in out["ratings"]}
        self.assertEqual(got, {("w1", "Josh"): 9, ("w1", "Mom"): 3, ("w2", "Josh"): 6})
        store.db.close()
        again = app.Store(path, self.d / "photos", self.d / "backups")  # restart changes nothing
        self.assertEqual(again.sync(out["rev"], [], [])["ratings"], [])
        again.db.close()


class PriceStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_price_synced_and_exported(self):
        store = app.Store(self.d / "wine.db", self.d / "photos", self.d / "backups")
        out = store.sync(0, [{"id": "p1", "name": "Rioja", "price": "14.99", "price_source": "Total Wine",
                              "price_url": "javascript:alert(1)", "updated_at": "2026-12-01T00:00:00.000Z"}], [])
        w = out["wines"][0]
        self.assertEqual((w["price"], w["price_source"], w["price_url"]), ("14.99", "Total Wine", ""))
        csv_text = store.export_csv()
        self.assertIn("price", csv_text.splitlines()[0])
        self.assertIn("14.99,Total Wine", csv_text)
        store.db.close()

    def test_old_database_gets_price_columns(self):
        import sqlite3
        path = self.d / "wine.db"
        old = sqlite3.connect(path)
        old.executescript("""CREATE TABLE wines (id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
            winery TEXT NOT NULL DEFAULT '', year TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT '',
            grape TEXT NOT NULL DEFAULT '', photo TEXT NOT NULL DEFAULT '', added_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
            rev INTEGER NOT NULL);
            INSERT INTO wines(id, name, created_at, updated_at, rev) VALUES('o1', 'Old one', 'x', 'x', 1);""")
        old.commit()
        old.close()
        store = app.Store(path, self.d / "photos", self.d / "backups")
        row = store.sync(0, [], [])["wines"][0]
        self.assertEqual((row["name"], row["price"]), ("Old one", ""))
        store.db.close()


class SpiritTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.store = app.Store(self.d / "wine.db", self.d / "photos", self.d / "backups")

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def bourbon(self, **kw):
        base = {"id": "s1", "category": "spirit", "name": "Eagle Rare", "winery": "Buffalo Trace",
                "type": "Bourbon", "age": "10 Year", "abv": "45", "updated_at": "2026-12-01T00:00:00.000Z"}
        base.update(kw)
        return base

    def test_spirit_saved_and_exported(self):
        w = self.store.sync(0, [self.bourbon()], [])["wines"][0]
        self.assertEqual((w["category"], w["type"], w["age"], w["abv"]), ("spirit", "Bourbon", "10 Year", "45"))
        csv_text = self.store.export_csv()
        self.assertTrue(csv_text.startswith("category,name,winery_or_distillery"))
        self.assertIn("Spirit,Eagle Rare,Buffalo Trace", csv_text)

    def test_wine_is_default_category(self):
        w = self.store.sync(0, [{"id": "w1", "name": "Rioja", "updated_at": "2026-12-01T00:00:00.000Z"}], [])
        self.assertEqual(w["wines"][0]["category"], "wine")
        w = self.store.sync(0, [{"id": "w2", "name": "X", "category": "beer",
                                 "updated_at": "2026-12-01T00:00:00.000Z"}], [])
        self.assertEqual([r["category"] for r in w["wines"]], ["wine", "wine"])

    def test_old_app_edit_keeps_spirit_fields(self):
        self.store.sync(0, [self.bourbon()], [])
        old_app = {"id": "s1", "name": "Eagle Rare 10", "winery": "Buffalo Trace", "type": "Bourbon",
                   "updated_at": "2026-12-02T00:00:00.000Z"}
        w = self.store.sync(0, [old_app], [])["wines"][0]
        self.assertEqual((w["name"], w["category"], w["age"], w["abv"]), ("Eagle Rare 10", "spirit", "10 Year", "45"))

    def test_clean_abv(self):
        for raw, want in (("45", "45"), ("45%", "45"), ("90 proof", "45"), (62.3, "62.3"),
                          ("123.4 proof", "61.7"), ("", ""), ("abc", ""), ("150", ""), ("0", "")):
            self.assertEqual(app.clean_abv(raw), want, raw)

    def test_old_database_becomes_wines(self):
        self.store.db.close()
        import sqlite3
        path = self.d / "old.db"
        old = sqlite3.connect(path)
        old.executescript("""CREATE TABLE wines (id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
            winery TEXT NOT NULL DEFAULT '', year TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT '',
            grape TEXT NOT NULL DEFAULT '', price TEXT NOT NULL DEFAULT '', price_source TEXT NOT NULL DEFAULT '',
            price_url TEXT NOT NULL DEFAULT '', price_checked_at TEXT NOT NULL DEFAULT '',
            photo TEXT NOT NULL DEFAULT '', added_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
            rev INTEGER NOT NULL);
            INSERT INTO wines(id, name, price, created_at, updated_at, rev) VALUES('o1', 'Old', '9.99', 'x', 'x', 1);""")
        old.commit()
        old.close()
        self.store = app.Store(path, self.d / "photos", self.d / "backups")
        row = self.store.sync(0, [], [])["wines"][0]
        self.assertEqual((row["name"], row["price"], row["category"], row["age"], row["abv"]),
                         ("Old", "9.99", "wine", "", ""))

    def test_label_reads_a_spirit(self):
        client = FakeClient({"category": "spirit", "name": "Lagavulin 16", "winery": "Lagavulin",
                             "year": "", "type": "Red", "spirit_type": "Scotch", "grape": "x",
                             "age": "16 Year", "abv": "86 proof", "label_box": None})
        out = app.read_label(TINY_JPEG, client=client)
        self.assertEqual((out["category"], out["type"], out["grape"], out["age"], out["abv"]),
                         ("spirit", "Scotch", "", "16 Year", "43"))

    def test_label_reads_a_wine(self):
        client = FakeClient({"category": "wine", "name": "Rioja", "type": "Red", "spirit_type": "Gin",
                             "age": "5", "abv": "14"})
        out = app.read_label(TINY_JPEG, client=client)
        self.assertEqual((out["category"], out["type"], out["age"], out["abv"]), ("wine", "Red", "", ""))

    def test_price_lookup_for_a_spirit(self):
        client = SearchClient({"found": False},
                              {"found": True, "price": "39.99", "store": "Caskers", "url": "https://caskers.com/x"})
        out = app.look_up_price(self.bourbon(), client=client)
        self.assertEqual((out["price"], out["price_source"]), ("39.99", "Caskers"))
        first = client.calls[0]["messages"][0]["content"]
        self.assertIn("this spirit", first)
        self.assertIn("distillery: Buffalo Trace", first)
        self.assertIn("age: 10 Year", first)
        self.assertIn("Caskers", client.calls[1]["messages"][0]["content"])


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        store = app.Store(d / "wine.db", d / "photos", d / "backups")
        cls.httpd, cls.store = app.make_server("127.0.0.1", 0, store)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        os.environ.pop("ANTHROPIC_API_KEY", None)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.store.db.close()
        cls.tmp.cleanup()

    def req(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data,
                                   headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def test_static_and_health(self):
        status, body, _ = self.req("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Family wine &amp; spirits", body)
        status, body, _ = self.req("/api/health")
        self.assertTrue(json.loads(body)["ok"])

    def test_path_traversal_blocked(self):
        status, _, _ = self.req("/../server/app.py")
        self.assertEqual(status, 404)
        status, _, _ = self.req("/photos/../wine.db")
        self.assertEqual(status, 404)

    def test_sync_and_csv(self):
        status, body, _ = self.req("/api/sync", {"since": 0, "wines": [
            {"id": "h1", "name": "Rioja", "updated_at": "2026-12-01T00:00:00.000Z", "photo_data": TINY_JPEG}],
            "ratings": [{"wine_id": "h1", "person": "Dad", "verdict": "love",
                         "updated_at": "2026-12-01T00:00:00.000Z"}]})
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["applied"], 2)
        status, body, headers = self.req(data["wines"][0]["photo"])
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        status, body, headers = self.req("/api/export.csv")
        self.assertIn("Rioja", body.decode())
        self.assertIn("attachment", headers["Content-Disposition"])

    def test_bad_sync_is_400(self):
        status, _, _ = self.req("/api/sync", {"wines": [{"id": "bad id!"}]})
        self.assertEqual(status, 400)

    def test_label_off_without_key(self):
        status, body, _ = self.req("/api/config")
        self.assertFalse(json.loads(body)["label_reading"])
        status, _, _ = self.req("/api/label", {"image": TINY_JPEG})
        self.assertEqual(status, 503)
        self.assertFalse(json.loads(self.req("/api/config")[1])["price_lookup"])
        status, _, _ = self.req("/api/price", WINE)
        self.assertEqual(status, 503)


if __name__ == "__main__":
    unittest.main()
