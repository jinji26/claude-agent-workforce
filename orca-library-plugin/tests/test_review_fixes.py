"""Regression tests for the 0.2.0 review findings: the scan/reload race, mesh req ids after a
page reload, uploads that send exactly Content-Length bytes, backslashes in print names, the
name used when Moonraker doesn't say where it put a file, one worker per queue after the tab is
reopened, junk mesh req ids, and mesh chunks that fit in one poll reply."""

import os
import threading
import time
import unittest
from unittest import mock

import fixtures
from fake_moonraker import FakeMoonraker
from helpers import of_type, pump
from test_v020 import V2Case, big_stl, drain_all, for_req, header, items_of, multipart_fields


class TestScanReloadRace(V2Case):
    def test_hello_while_pruning_still_gets_scan_done(self):
        self.add_root()
        orig = self.engine.prune_thumbs
        pruning = threading.Event()

        def slow_prune(keep):
            pruning.set()
            time.sleep(0.6)
            orig(keep)

        self.engine.prune_thumbs = slow_prune
        self.engine.handle({"type": "rescan"})
        pump(self.engine, until=lambda its: of_type(its, "scan_done"))
        self.assertTrue(pruning.wait(5), "the rescan never reached pruning")
        after = self.hello()                  # page reloaded while the scan job is still pruning
        self.assertEqual(len(of_type(after, "scan_begin")), len(of_type(after, "scan_done")), after)
        self.assertTrue(of_type(after, "scan_done"), [i["type"] for i in after])
        self.assertFalse(self.engine.scan_running)
        self.assertEqual(self.engine.scans_pending, 0)


class TestMeshAfterReload(V2Case):
    def setUp(self):
        super().setUp()
        self.big = fixtures.write(os.path.join(self.root, "big", "big.stl"), big_stl(200000))
        self.add_root()

    def test_low_req_after_reload_is_not_dropped(self):
        items = self.send({"type": "mesh", "path": self.p["bin_stl"], "req": 40, "purpose": "view"})
        self.assertEqual(len(for_req(items, 40, "mesh_done")), 1)
        self.hello()                          # the new page counts its req ids from scratch
        items = self.send({"type": "mesh", "path": self.p["bin_stl"], "req": 1, "purpose": "view"})
        self.assertEqual(len(for_req(items, 1, "mesh_done")), 1, items)

    def test_old_reader_never_streams_under_a_reused_req(self):
        self.engine.handle({"type": "mesh", "path": self.big, "req": 1, "purpose": "view"})
        end = time.time() + 10
        while 1 not in self.engine.readers:   # loaded, nothing drained: the old page went away
            self.assertLess(time.time(), end, "big mesh never loaded")
            time.sleep(0.01)
        self.engine.handle({"type": "hello"})   # reloaded page; nothing polled in between
        items = self.send({"type": "mesh", "path": self.p["bin_stl"], "req": 1, "purpose": "thumb"})
        begins = for_req(items, 1, "mesh_begin")
        self.assertEqual(len(begins), 1, [(i["type"], i.get("bytes")) for i in items])
        self.assertEqual(begins[0]["bytes"], os.path.getsize(self.p["bin_stl"]))

    def test_job_from_before_reload_cannot_add_a_reader(self):
        with self.engine.lock:
            old_gen = self.engine.page_gen
        self.hello()
        self.engine.job_mesh(self.p["bin_stl"], 5, "view", old_gen)   # an old job finishing late
        self.assertNotIn(5, self.engine.readers)
        self.assertFalse(self.engine.mesh_jobs)
        self.assertFalse(for_req(pump(self.engine), 5))

    def test_cancel_after_reload_still_works(self):
        self.hello()
        self.engine.handle({"type": "mesh", "path": self.big, "req": 3, "purpose": "view"})
        self.engine.handle({"type": "cancel_mesh", "req": 3})
        self.assertFalse(for_req(pump(self.engine), 3))
        self.assertFalse(self.engine.mesh_jobs)
        self.assertFalse(self.engine.mesh_cancelled)

    def test_junk_mesh_req_is_ignored(self):
        for junk in ("abc", [1], {"x": 1}, "1.5"):
            self.engine.handle({"type": "mesh", "path": self.p["bin_stl"], "req": junk, "purpose": "view"})
        items = pump(self.engine)
        self.assertFalse(of_type(items, "error"), items)
        self.assertFalse(of_type(items, "mesh_begin"), items)
        self.assertEqual(self.engine.drain()["busy"], 0)


class TestMeshChunkFitsBudget(V2Case):
    def test_full_chunk_fits_in_a_reply_with_its_begin(self):
        lib = self.lib
        self.assertLessEqual(4 * -(-lib.CHUNK // 3) + 1000, lib.POLL_BUDGET)
        big = fixtures.write(os.path.join(self.root, "big", "big.stl"), big_stl(240000))
        self.add_root()
        self.engine.handle({"type": "mesh", "path": big, "req": 7, "purpose": "view"})
        replies = drain_all(self.engine)
        first = [d for d in replies if for_req(d["items"], 7, "mesh_begin")]
        self.assertEqual(len(first), 1)
        self.assertEqual([c["i"] for c in for_req(first[0]["items"], 7, "mesh_chunk")], [0],
                         "a full chunk should share the reply with mesh_begin")
        self.assertEqual(len(for_req(items_of(replies), 7, "mesh_done")), 1)


class TestUploadExactSize(V2Case):
    def upload(self, path):
        items = self.send({"type": "upload", "path": path, "print": False}, timeout=20)
        done = of_type(items, "upload_done")
        self.assertEqual(len(done), 1, items)
        return done[0]

    def fake_size(self, path, delta):
        real = os.path.getsize
        return mock.patch.object(self.lib.os.path, "getsize",
                                 lambda p: real(p) + (delta if p == path else 0))

    def test_file_shorter_than_size_stops_with_friendly_error(self):
        self.add_root()
        with FakeMoonraker() as fake:
            self.point_at(fake)
            t0 = time.time()
            with self.fake_size(self.p["gcode"], 1000):
                done = self.upload(self.p["gcode"])
        self.assertLess(time.time() - t0, 15, "upload hung waiting for bytes that never came")
        self.assertFalse(done["ok"], done)
        self.assertIn("changed while it was being sent", done["text"])
        self.assertEqual(fake.prints, [])

    def test_file_longer_than_size_sends_exactly_size(self):
        self.add_root()
        with open(self.p["gcode"], "rb") as f:
            src = f.read()
        with FakeMoonraker() as fake:
            self.point_at(fake)
            with self.fake_size(self.p["gcode"], -100):
                done = self.upload(self.p["gcode"])
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["size"], len(src) - 100)
        up = fake.uploads[0]
        self.assertEqual(int(header(up["headers"], "Content-Length")), len(up["body"]))
        fields, closed = multipart_fields(up["body"], header(up["headers"], "Content-Type"))
        self.assertTrue(closed)
        self.assertEqual(fields["file"], src[:-100])

    def test_reply_without_path_uses_the_sent_name(self):
        quoted = fixtures.write(os.path.join(self.root, "gcode", 'my "best" part.gcode'), b"G28\nG1 X1\n")
        self.add_root()
        with FakeMoonraker() as fake:
            fake.upload_reply = {"result": {"action": "create_file"}}
            self.point_at(fake)
            done = self.upload(quoted)
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["remote"], "my _best_ part.gcode")


class TestStartPrintBackslash(V2Case):
    def test_backslash_names_rejected_not_rewritten(self):
        with FakeMoonraker(state="standby") as fake:
            self.point_at(fake)
            for bad in ("sub\\vase.gcode", "a\\b\\c.gcode", "\\x.gcode"):
                items = self.send({"type": "start_print", "filename": bad})
                self.assertTrue(of_type(items, "notice"), bad)
                self.assertFalse(of_type(items, "print_started"), bad)
        self.assertEqual(fake.requests, [])
        self.assertEqual(fake.prints, [])


class TestOneWorkerPerQueue(V2Case):
    def test_reopen_while_a_job_runs_never_runs_two_main_workers(self):
        e = self.engine
        lk = threading.Lock()
        stats = {"cur": 0, "max": 0, "ran": []}
        started = threading.Event()

        def job_track(name, dur):
            with lk:
                stats["cur"] += 1
                stats["max"] = max(stats["max"], stats["cur"])
            started.set()
            time.sleep(dur)
            with lk:
                stats["cur"] -= 1
                stats["ran"].append(name)

        e.job_track = job_track
        e.put("main", "track", "slow", 0.8)
        self.assertTrue(started.wait(5), "the first job never started")
        e.stop.set()                          # tab unloaded mid-job...
        e.start()                             # ...and reopened
        e.put("main", "track", "a", 0.05)
        e.put("main", "track", "b", 0.05)
        pump(e, timeout=10)
        self.assertEqual(sorted(stats["ran"]), ["a", "b", "slow"])
        self.assertEqual(stats["max"], 1, "two workers ran main-queue jobs at once")
        time.sleep(0.1)
        with e.lock:
            alive = [t for t, _s in e.worker_threads.get("library-main", []) if t.is_alive()]
        self.assertEqual(len(alive), 1)


if __name__ == "__main__":
    unittest.main()
