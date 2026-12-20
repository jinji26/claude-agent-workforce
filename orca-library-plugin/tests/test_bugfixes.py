"""Tests for known bugs (B1, B2, B5, B6, B7).

These are EXPECTED TO FAIL until the fixes land. They are not skipped on purpose:
run them, report the failures as "expected failures", and they should turn green
once each bug is fixed.
"""

import json
import os
import time

import fixtures
from helpers import EngineCase, of_type, pump


class BugCase(EngineCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "models")
        self.p = fixtures.build_library(self.root)

    def add_root(self):
        self.send({"type": "add_folder", "path": self.root})

    def key(self, path):
        return self.lib.file_key(path, os.stat(path))


class TestB2OneThumbReplyPerRequest(BugCase):
    """The page counts thumbnails in flight and only lowers the count when a 'thumb'
    reply arrives, so every request needs exactly one reply or the page stalls."""

    def test_disallowed_path_gets_a_reply(self):
        self.add_root()
        outside = fixtures.write(os.path.join(self.tmp, "elsewhere", "x.stl"), fixtures.binary_stl(1))
        k = self.key(outside)
        items = self.send({"type": "thumb", "path": outside, "k": k})
        th = [t for t in of_type(items, "thumb") if t["k"] == k]
        self.assertEqual(len(th), 1, items)
        self.assertIsNone(th[0]["url"])

    def test_bad_key_gets_a_reply(self):
        self.add_root()
        items = self.send({"type": "thumb", "path": self.p["bin_stl"], "k": "nothex"})
        self.assertEqual(len([t for t in of_type(items, "thumb") if t["k"] == "nothex"]), 1, items)

    def test_corrupt_file_gets_a_reply(self):
        self.add_root()
        path = self.p["png_3mf"]
        with open(path, "wb") as f:          # not a zip any more
            f.write(b"this is not a zip file")
        k = self.key(path)
        self.send({"type": "rescan"})
        items = self.send({"type": "thumb", "path": path, "k": k})
        self.assertEqual(len([t for t in of_type(items, "thumb") if t["k"] == k]), 1, items)
        self.assertFalse(of_type(items, "error"), items)

    def test_vanished_file_gets_a_reply(self):
        self.add_root()
        path = self.p["gcode"]
        k = self.key(path)
        os.remove(path)                      # deleted after the scan: opening it fails
        items = self.send({"type": "thumb", "path": path, "k": k})
        self.assertEqual(len([t for t in of_type(items, "thumb") if t["k"] == k]), 1, items)
        self.assertFalse(of_type(items, "error"), items)

    def test_duplicate_request_gets_a_reply_each(self):
        self.add_root()
        path = self.p["gcode"]
        k = self.key(path)
        self.engine.handle({"type": "thumb", "path": path, "k": k})
        self.engine.handle({"type": "thumb", "path": path, "k": k})
        items = pump(self.engine)
        self.assertEqual(len([t for t in of_type(items, "thumb") if t["k"] == k]), 2, items)


class TestB6TruncatedRemembered(BugCase):
    def test_cached_resend_keeps_truncated_flag(self):
        old = self.lib.MAX_FILES
        self.lib.MAX_FILES = 3
        try:
            self.add_root()
            items = self.send({"type": "rescan"})
            self.assertTrue(of_type(items, "scan_done")[-1]["truncated"])
            items = self.send({"type": "hello"})
        finally:
            self.lib.MAX_FILES = old
        done = of_type(items, "scan_done")[-1]
        self.assertEqual(done["count"], 3)
        self.assertTrue(done["truncated"], "a re-sent truncated scan must still say truncated")


class TestB7CorruptSettingsTypes(BugCase):
    def test_wrong_types_do_not_crash(self):
        self.write_settings({"folders": self.root, "favorites": "not-a-list", "printer_ip": 12345,
                             "stl_thumbs": "yes", "sort": ["name"]})
        items = self.send({"type": "hello"})
        items += self.send({"type": "toggle_fav", "path": self.p["bin_stl"]})
        items += self.send({"type": "set_option", "key": "sort", "value": "name"})
        self.assertFalse(of_type(items, "error"), [i for i in items if i["type"] == "error"])
        s = of_type(items, "settings")[-1]["settings"]
        self.assertIsInstance(s["folders"], list)
        self.assertIsInstance(s["favorites"], list)
        self.assertIn(self.p["bin_stl"], s["favorites"])
        self.assertIsInstance(s["printer_ip"], str)
        self.assertIsInstance(s["stl_thumbs"], bool)
        self.assertEqual(s["sort"], "name")
        with open(os.path.join(self.storage, "library_settings.json"), encoding="utf-8") as f:
            self.assertIsInstance(json.load(f)["favorites"], list)


class TestB1RestartAfterStop(BugCase):
    def test_engine_works_again_after_unload_and_reload(self):
        lib = self.lib
        page = lib.LibraryPage()
        old = lib.ENGINE
        lib.ENGINE = self.engine
        try:
            page.on_message({"type": "hello"})
            pump(self.engine)
            page.on_unload()
            time.sleep(1.3)                  # worker threads notice the stop flag within ~1 s
            page.on_load()
            page.on_message({"type": "hello"})
            got = []
            end = time.time() + 3
            while time.time() < end and not of_type(got, "settings"):
                page.on_message({"type": "poll"})
                got.extend(page.messages[-1]["items"])
                time.sleep(0.02)
        finally:
            lib.ENGINE = old
        self.assertTrue(of_type(got, "settings"), "no reply after the tab was reloaded: %r" % got)


class TestB5PollBudget(BugCase):
    def test_reply_size_counts_thumbnail_urls(self):
        e = self.lib.Engine()
        e.storage = self.storage
        self.engines.append(e)
        url = "data:image/png;base64," + "A" * (1024 * 1024)
        for i in range(12):
            e.emit({"type": "thumb", "k": "%020x" % i, "url": url, "info": None})
        sizes = []
        for _ in range(20):
            d = e.drain()
            if not d["items"]:
                break
            sizes.append(len(json.dumps(d)))
        self.assertTrue(sizes)
        self.assertLessEqual(max(sizes), self.lib.POLL_BUDGET,
                             "one poll reply was %d bytes, budget is %d" % (max(sizes), self.lib.POLL_BUDGET))
        self.assertGreaterEqual(len(sizes), 2, "12 MB of thumbnails can't fit in one reply")
