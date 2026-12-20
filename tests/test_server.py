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

    def test_refusal_raises(self):
        with self.assertRaises(RuntimeError):
            app.read_label(TINY_JPEG, client=FakeClient({}, stop_reason="refusal"))

    def test_bad_image(self):
        with self.assertRaises(ValueError):
            app.read_label("not an image", client=FakeClient({}))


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
        self.assertIn(b"Family wine list", body)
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


if __name__ == "__main__":
    unittest.main()
