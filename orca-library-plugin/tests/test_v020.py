"""Tests for what changed in 0.2.0: lazy mesh streaming and cancel, STL thinning, low-memory
3MF parsing, the faster folder walk, sending G-code / starting prints, Moonraker API keys,
printer thumbnails in the history, saved model sizes and the new sort option."""

import base64
import json
import os
import random
import re
import tracemalloc
import unittest
import zipfile

import fixtures
from fake_moonraker import JOBS, FakeMoonraker
from helpers import EngineCase, library, of_type, pump


def big_stl(n, seed=1):
    """A binary STL with n triangles of random (but repeatable) bytes. The plugin only
    checks the header count and size, so this is valid for the mesh path."""
    body = random.Random(seed).randbytes(n * 50)
    return b"big test stl".ljust(80, b"\x00") + n.to_bytes(4, "little") + body


def header(headers, name):
    """Case-insensitive header lookup in a dict recorded by the fake."""
    for k, v in headers.items():
        if k.lower() == name.lower():
            return v
    return None


def drain_all(engine, timeout=15.0):
    """Every drain() reply (the whole dict) until nothing is busy."""
    import time
    replies = []
    end = time.time() + timeout
    while True:
        d = engine.drain()
        replies.append(d)
        if d["busy"] == 0 and not d["items"]:
            return replies
        if time.time() > end:
            raise AssertionError("engine still busy after %.1fs" % timeout)
        if not d["items"]:
            time.sleep(0.01)


def items_of(replies):
    out = []
    for d in replies:
        out.extend(d["items"])
    return out


def for_req(items, req, t=None):
    return [i for i in items if i.get("req") == req and (t is None or i.get("type") == t)]


class V2Case(EngineCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "models")
        self.p = fixtures.build_library(self.root)

    def add_root(self):
        items = self.send({"type": "add_folder", "path": self.root})
        self.assertTrue(of_type(items, "scan_done"), items)
        return items

    def key(self, path):
        return self.lib.file_key(path, os.stat(path))

    def point_at(self, fake):
        self.send({"type": "set_option", "key": "printer_ip", "value": fake.address})

    def saved(self):
        with open(os.path.join(self.storage, "library_settings.json"), encoding="utf-8") as f:
            return json.load(f)


# ---------------------------------------------------------------------------
# mesh streaming: lazy chunks, cancel, newer view wins
# ---------------------------------------------------------------------------

class TestMeshStreaming(V2Case):
    def setUp(self):
        super().setUp()
        # 240k triangles = 12 MB = 4 chunks at the default CHUNK
        self.big = fixtures.write(os.path.join(self.root, "big", "big.stl"), big_stl(240000))
        self.add_root()

    def joined(self, items, req):
        chunks = sorted(for_req(items, req, "mesh_chunk"), key=lambda c: c["i"])
        return b"".join(base64.b64decode(c["b64"]) for c in chunks)

    def start_big(self, req, purpose="view"):
        """Ask for the big mesh and stop polling as soon as its mesh_begin arrived."""
        return self.send({"type": "mesh", "path": self.big, "req": req, "purpose": purpose},
                         until=lambda its: for_req(its, req, "mesh_begin"))

    def test_every_reply_within_budget_and_bytes_match(self):
        self.engine.handle({"type": "mesh", "path": self.big, "req": 1, "purpose": "view"})
        replies = drain_all(self.engine)
        for d in replies:
            size = len(json.dumps(d))
            self.assertTrue(size <= self.lib.POLL_BUDGET or len(d["items"]) == 1,
                            "reply of %d bytes with %d items" % (size, len(d["items"])))
        items = items_of(replies)
        begin = for_req(items, 1, "mesh_begin")
        self.assertEqual(len(begin), 1)
        with open(self.big, "rb") as f:
            src = f.read()
        self.assertEqual(begin[0]["bytes"], len(src))
        self.assertEqual(begin[0]["chunks"], len(for_req(items, 1, "mesh_chunk")))
        self.assertGreater(begin[0]["chunks"], 1)
        self.assertEqual([c["i"] for c in for_req(items, 1, "mesh_chunk")], list(range(begin[0]["chunks"])))
        self.assertEqual(self.joined(items, 1), src)
        self.assertEqual(len(for_req(items, 1, "mesh_done")), 1)
        # begin comes first and done last
        order = [i["type"] for i in for_req(items, 1)]
        self.assertEqual(order[0], "mesh_begin")
        self.assertEqual(order[-1], "mesh_done")

    def test_small_chunks_are_packed_within_budget(self):
        old = self.lib.CHUNK
        self.lib.CHUNK = 200000
        try:
            self.engine.handle({"type": "mesh", "path": self.big, "req": 2, "purpose": "view"})
            replies = drain_all(self.engine)
        finally:
            self.lib.CHUNK = old
        for d in replies:
            self.assertLessEqual(len(json.dumps(d)), self.lib.POLL_BUDGET)
        self.assertTrue(any(len(of_type(d["items"], "mesh_chunk")) > 1 for d in replies),
                        "small chunks should share a reply")
        items = items_of(replies)
        with open(self.big, "rb") as f:
            self.assertEqual(self.joined(items, 2), f.read())
        self.assertEqual(for_req(items, 2, "mesh_begin")[0]["chunks"], -(-12000084 // 200000))

    def test_cancel_while_streaming(self):
        self.start_big(5)
        self.engine.handle({"type": "cancel_mesh", "req": 5})
        rest = pump(self.engine)             # returns only once busy is 0
        self.assertFalse(for_req(rest, 5, "mesh_chunk"), "chunks kept coming after cancel")
        self.assertFalse(for_req(rest, 5, "mesh_done"))
        self.assertEqual(self.engine.drain()["busy"], 0)
        self.assertNotIn(5, self.engine.readers)

    def test_cancel_before_loaded(self):
        self.engine.handle({"type": "mesh", "path": self.big, "req": 6, "purpose": "view"})
        self.engine.handle({"type": "cancel_mesh", "req": 6})
        items = pump(self.engine)
        self.assertFalse(for_req(items, 6), items)
        self.assertEqual(self.engine.drain()["busy"], 0)
        self.assertFalse(self.engine.mesh_jobs)
        self.assertFalse(self.engine.mesh_cancelled)

    def test_cancel_with_junk_req_is_ignored(self):
        self.engine.handle({"type": "cancel_mesh", "req": "abc"})
        self.engine.handle({"type": "cancel_mesh", "req": 999})
        items = pump(self.engine)
        self.assertFalse(of_type(items, "error"), items)
        self.assertEqual(self.engine.drain()["busy"], 0)

    def test_newer_view_drops_older_view_reader(self):
        self.start_big(10)
        rest = self.send({"type": "mesh", "path": self.p["bin_stl"], "req": 11, "purpose": "view"})
        self.assertFalse(for_req(rest, 10, "mesh_chunk"), "older view kept streaming")
        self.assertFalse(for_req(rest, 10, "mesh_done"))
        self.assertEqual(len(for_req(rest, 11, "mesh_done")), 1)
        with open(self.p["bin_stl"], "rb") as f:
            self.assertEqual(self.joined(rest, 11), f.read())

    def test_older_view_arriving_late_is_dropped(self):
        self.engine.handle({"type": "mesh", "path": self.p["bin_stl"], "req": 21, "purpose": "view"})
        self.engine.handle({"type": "mesh", "path": self.p["bin_stl"], "req": 20,
                            "purpose": "view"})
        items = pump(self.engine)
        self.assertEqual(len(for_req(items, 21, "mesh_done")), 1)
        self.assertFalse(for_req(items, 20), "a view older than the newest one should be dropped")

    def test_new_view_keeps_thumb_reader(self):
        self.start_big(30, purpose="thumb")
        rest = self.send({"type": "mesh", "path": self.p["bin_stl"], "req": 31, "purpose": "view"})
        self.assertEqual(len(for_req(rest, 31, "mesh_done")), 1)
        self.assertEqual(len(for_req(rest, 30, "mesh_done")), 1, "a thumbnail render isn't a view")


# ---------------------------------------------------------------------------
# STL thinning
# ---------------------------------------------------------------------------

class TestThinStl(unittest.TestCase):
    def setUp(self):
        self.lib = library()

    def test_count_of_binary(self):
        self.assertEqual(self.lib.stl_binary_count(fixtures.binary_stl(12)), 12)
        self.assertEqual(self.lib.stl_binary_count(fixtures.binary_stl(6, trailing=b"\x00" * 3)), 6)
        self.assertEqual(self.lib.stl_binary_count(fixtures.binary_stl(7, header=b"solid exported by CAD")), 7)

    def test_count_of_non_binary(self):
        self.assertIsNone(self.lib.stl_binary_count(fixtures.ascii_stl(5)))
        self.assertIsNone(self.lib.stl_binary_count(b"short"))
        self.assertIsNone(self.lib.stl_binary_count(fixtures.binary_stl(12)[:-10]))  # truncated

    def test_thinned_output_is_valid(self):
        raw = big_stl(1000)
        out, note = self.lib.thin_stl(raw, max_tris=100)
        n = int.from_bytes(out[80:84], "little")
        self.assertEqual(len(out), 84 + 50 * n, "header count must match the records")
        self.assertLessEqual(n, 100)
        self.assertGreater(n, 50)
        self.assertEqual(out[:80], raw[:80])
        k = 10
        for j in range(n):
            self.assertEqual(out[84 + 50 * j:84 + 50 * (j + 1)], raw[84 + 50 * k * j:84 + 50 * (k * j + 1)])
        self.assertIn("1 in 10", note)
        self.assertEqual(self.lib.stl_binary_count(out), n)

    def test_uneven_thinning_count(self):
        raw = big_stl(1003)
        out, _ = self.lib.thin_stl(raw, max_tris=100)
        n = int.from_bytes(out[80:84], "little")
        self.assertEqual(len(out), 84 + 50 * n)
        self.assertLessEqual(n, 100)

    def test_small_and_ascii_pass_through(self):
        small = fixtures.binary_stl(12)
        out, note = self.lib.thin_stl(small, max_tris=100)
        self.assertIs(out, small)
        self.assertEqual(note, "")
        exact = big_stl(100)
        self.assertIs(self.lib.thin_stl(exact, max_tris=100)[0], exact)
        asc = fixtures.ascii_stl(500)
        out, note = self.lib.thin_stl(asc, max_tris=10)
        self.assertIs(out, asc)
        self.assertEqual(note, "")


# ---------------------------------------------------------------------------
# 3MF parse memory
# ---------------------------------------------------------------------------

def grid_3mf(path, side=318):
    """A 3MF whose one object is a side x side vertex grid: 2*(side-1)^2 triangles."""
    vs = ['<vertex x="%d" y="%d" z="%d"/>' % (x, y, (x * y) % 7) for y in range(side) for x in range(side)]
    ts = []
    for y in range(side - 1):
        for x in range(side - 1):
            a = y * side + x
            ts.append('<triangle v1="%d" v2="%d" v3="%d"/>' % (a, a + 1, a + side))
            ts.append('<triangle v1="%d" v2="%d" v3="%d"/>' % (a + 1, a + side + 1, a + side))
    model = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xmlns="%s"><resources>'
             '<object id="1" type="model"><mesh><vertices>%s</vertices><triangles>%s</triangles></mesh>'
             '</object></resources><build><item objectid="1"/></build></model>'
             % (fixtures.NS, "\n".join(vs), "\n".join(ts)))
    fixtures.write_zip(path, {"[Content_Types].xml": fixtures.CT, "_rels/.rels": fixtures.RELS,
                              "3D/3dmodel.model": model})
    return 2 * (side - 1) ** 2


class TestParseModelMemory(unittest.TestCase):
    def test_200k_triangle_parse_peak(self):
        import shutil
        import tempfile
        lib = library()
        tmp = tempfile.mkdtemp(prefix="orca-lib-mem-")
        try:
            path = os.path.join(tmp, "grid.3mf")
            n = grid_3mf(path)
            self.assertGreaterEqual(n, 200000)
            with zipfile.ZipFile(path) as z:
                tracemalloc.start()
                try:
                    with z.open("3D/3dmodel.model") as f:
                        objects, build = lib.parse_model(f)
                    _cur, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
            self.assertEqual(len(objects["1"]["t"]), 3 * n)
            self.assertEqual(len(objects["1"]["v"]), 3 * 318 * 318)
            self.assertEqual(len(build), 1)
            self.assertLess(peak, 15 * 1024 * 1024, "parse peak was %.1f MB" % (peak / 1048576))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# folder walk
# ---------------------------------------------------------------------------

class TestWalkFiles(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.lib = library()
        self.tmp = tempfile.mkdtemp(prefix="orca-lib-walk-")
        self.root = os.path.join(self.tmp, "root")
        w = fixtures.write
        w(os.path.join(self.root, "top.stl"), b"x")
        w(os.path.join(self.root, "b", "x.stl"), b"x")
        w(os.path.join(self.root, "b", "c", "y.stl"), b"x")
        w(os.path.join(self.root, "a_dir", "z.stl"), b"x")
        w(os.path.join(self.root, "m", "w.stl"), b"x")
        w(os.path.join(self.root, ".hidden", "h.stl"), b"x")
        w(os.path.join(self.root, "node_modules", "n.stl"), b"x")
        w(os.path.join(self.root, "AppData", "ad.stl"), b"x")     # SKIP_DIRS match is case-insensitive
        w(os.path.join(self.tmp, "outside", "o.stl"), b"x")
        os.symlink(os.path.join(self.tmp, "outside"), os.path.join(self.root, "link_out"))
        os.symlink(os.path.join(self.root, "b"), os.path.join(self.root, "link_loop"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_order_and_skips(self):
        walked = list(self.lib.walk_files(self.root))
        folders = [os.path.relpath(d, self.root) for d, _ in walked]
        self.assertEqual(folders, [".", "a_dir", "b", os.path.join("b", "c"), "m"])
        names = {os.path.relpath(d, self.root): sorted(e.name for e in ents) for d, ents in walked}
        self.assertEqual(names["."], ["top.stl"])        # folder links aren't listed as files either
        self.assertEqual(names["b"], ["x.stl"])
        all_names = [n for v in names.values() for n in v]
        for hidden in ("h.stl", "n.stl", "ad.stl", "o.stl"):
            self.assertNotIn(hidden, all_names)
        self.assertEqual(all_names.count("x.stl"), 1, "a link back into the tree must not be walked")

    def test_missing_root_yields_nothing(self):
        self.assertEqual(list(self.lib.walk_files(os.path.join(self.tmp, "nope"))), [])


# ---------------------------------------------------------------------------
# send to printer
# ---------------------------------------------------------------------------

def multipart_fields(body, content_type):
    boundary = re.search(r"boundary=(.+)$", content_type).group(1).encode()
    fields = {}
    for part in body.split(b"--" + boundary)[1:-1]:
        head, _, data = part.partition(b"\r\n\r\n")
        name = re.search(rb'name="([^"]+)"', head).group(1).decode()
        fields[name] = data[:-2] if data.endswith(b"\r\n") else data
    return fields, body.rstrip().endswith(b"--" + boundary + b"--")


class TestUpload(V2Case):
    def upload(self, path, then_print=False):
        items = self.send({"type": "upload", "path": path, "print": then_print})
        done = of_type(items, "upload_done")
        self.assertEqual(len(done), 1, items)
        return items, done[0]

    def posts(self, fake):
        return [r for r in fake.requests if r[0] == "POST"]

    def test_upload_sends_exact_bytes_and_never_prints(self):
        self.add_root()
        with FakeMoonraker() as fake:
            self.point_at(fake)
            items, done = self.upload(self.p["gcode"])
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["remote"], "benchy_PLA.gcode")
        with open(self.p["gcode"], "rb") as f:
            src = f.read()
        self.assertEqual(done["size"], len(src))
        self.assertEqual(len(fake.uploads), 1)
        up = fake.uploads[0]
        fields, closed = multipart_fields(up["body"], header(up["headers"], "Content-Type"))
        self.assertTrue(closed, "multipart body not closed")
        self.assertEqual(fields["root"], b"gcodes")
        self.assertEqual(fields["file"], src)
        self.assertEqual(int(header(up["headers"], "Content-Length")), len(up["body"]))
        self.assertEqual(fake.prints, [])
        self.assertFalse([r for r in fake.requests if "/printer/print/" in r[1]])
        prog = of_type(items, "upload_progress")
        self.assertTrue(prog)
        self.assertEqual(prog[0]["sent"], 0)
        self.assertEqual(prog[0]["total"], len(src))

    def test_upload_with_print_flag_still_only_uploads(self):
        self.add_root()
        with FakeMoonraker(state="standby") as fake:
            self.point_at(fake)
            _items, done = self.upload(self.p["gcode"], then_print=True)
        self.assertTrue(done["ok"], done)
        self.assertTrue(done["print"])
        self.assertEqual(fake.prints, [], "the page confirms before printing: upload must not start it")

    def test_multi_chunk_upload_bytes_match(self):
        big = fixtures.write(os.path.join(self.root, "gcode", "big.gcode"),
                             b"".join(b"G1 X%d Y%d E0.01\n" % (i, i) for i in range(160000)))
        self.assertGreater(os.path.getsize(big), 2 * self.lib.UPLOAD_CHUNK)
        self.add_root()
        with FakeMoonraker() as fake:
            self.point_at(fake)
            _items, done = self.upload(big)
        self.assertTrue(done["ok"], done)
        fields, _ = multipart_fields(fake.uploads[0]["body"], header(fake.uploads[0]["headers"], "Content-Type"))
        with open(big, "rb") as f:
            self.assertEqual(fields["file"], f.read())

    def test_refuses_file_outside_library(self):
        self.add_root()
        outside = fixtures.write(os.path.join(self.tmp, "elsewhere", "x.gcode"), b"G28\n")
        with FakeMoonraker() as fake:
            self.point_at(fake)
            _items, done = self.upload(outside)
        self.assertFalse(done["ok"])
        self.assertIn("library", done["text"])
        self.assertEqual(self.posts(fake), [])

    def test_refuses_non_gcode(self):
        self.add_root()
        with FakeMoonraker() as fake:
            self.point_at(fake)
            _items, done = self.upload(self.p["bin_stl"])
        self.assertFalse(done["ok"])
        self.assertIn("G-code", done["text"])
        self.assertEqual(fake.requests, [])

    def test_second_upload_while_busy_is_refused(self):
        self.add_root()
        with FakeMoonraker() as fake:
            self.point_at(fake)
            self.engine.handle({"type": "upload", "path": self.p["gcode"], "print": False})
            self.engine.handle({"type": "upload", "path": self.p["gco"], "print": False})
            items = pump(self.engine)
        self.assertEqual(len(of_type(items, "upload_done")), 1)
        self.assertTrue(any("Already sending" in n["text"] for n in of_type(items, "notice")))
        self.assertEqual(len(fake.uploads), 1)
        # and the flag is cleared afterwards
        with FakeMoonraker() as fake2:
            self.point_at(fake2)
            _items, done = self.upload(self.p["gco"])
        self.assertTrue(done["ok"], done)


class TestStartPrint(V2Case):
    def start(self, filename):
        return self.send({"type": "start_print", "filename": filename})

    def print_posts(self, fake):
        return [r for r in fake.requests if r[0] == "POST" and r[1].startswith("/printer/print/start")]

    def test_refused_while_printing(self):
        for state in ("printing", "paused"):
            with FakeMoonraker(state=state) as fake:
                self.point_at(fake)
                items = self.start("benchy_PLA.gcode")
            self.assertEqual(self.print_posts(fake), [], state)
            self.assertEqual(fake.prints, [])
            self.assertFalse(of_type(items, "print_started"))
            self.assertTrue(any(n["level"] == "warn" and "Didn't start" in n["text"]
                                for n in of_type(items, "notice")), items)

    def test_accepted_once_when_standby(self):
        with FakeMoonraker(state="standby") as fake:
            self.point_at(fake)
            self.engine.handle({"type": "start_print", "filename": "sub dir/vase.gcode"})
            self.engine.handle({"type": "start_print", "filename": "sub dir/vase.gcode"})  # double click
            items = pump(self.engine)
        self.assertEqual(len(self.print_posts(fake)), 1)
        self.assertEqual(len(fake.prints), 1)
        self.assertEqual(fake.prints[0]["query"], {"filename": ["sub dir/vase.gcode"]})
        self.assertEqual(of_type(items, "print_started"), [{"type": "print_started", "filename": "sub dir/vase.gcode"}])

    def test_other_ready_states_accepted(self):
        for state in ("complete", "cancelled"):
            with FakeMoonraker(state=state) as fake:
                self.point_at(fake)
                self.start("a.gcode")
            self.assertEqual(len(fake.prints), 1, state)

    def test_bad_filenames_rejected_without_contacting_printer(self):
        with FakeMoonraker(state="standby") as fake:
            self.point_at(fake)
            for bad in ("../x.gcode", "/abs.gcode", "a/../../x.gcode", "..\\x.gcode", "x.stl", "", "..",
                        "x" * 1100 + ".gcode"):
                items = self.start(bad)
                self.assertTrue(of_type(items, "notice"), bad)
                self.assertFalse(of_type(items, "print_started"), bad)
        self.assertEqual(fake.requests, [])


# ---------------------------------------------------------------------------
# Moonraker API key and 401
# ---------------------------------------------------------------------------

class TestAuth(V2Case):
    def test_401_replies_carry_auth_and_friendly_text(self):
        self.add_root()
        with FakeMoonraker(mode="401") as fake:
            self.point_at(fake)
            printer = of_type(self.send({"type": "printer"}), "printer")[0]
            history = of_type(self.send({"type": "history"}), "history")[0]
            upload = of_type(self.send({"type": "upload", "path": self.p["gcode"]}), "upload_done")[0]
            start = of_type(self.send({"type": "start_print", "filename": "a.gcode"}), "notice")
        for r in (printer, history):
            self.assertFalse(r["ok"])
            self.assertTrue(r["auth"], r)
            self.assertIn("API key", r["text"])
        self.assertFalse(upload["ok"])
        self.assertIn("API key", upload["text"])
        self.assertEqual(len(start), 1)
        self.assertIn("API key", start[0]["text"])
        self.assertEqual([r for r in fake.requests if r[0] == "POST"], [])

    def test_key_sent_as_header(self):
        self.add_root()
        self.send({"type": "set_option", "key": "moonraker_api_key", "value": " abcDEF123 "})
        self.assertEqual(self.saved()["moonraker_api_key"], "abcDEF123")
        with FakeMoonraker(state="standby") as fake:
            self.point_at(fake)
            self.send({"type": "printer"})
            self.send({"type": "upload", "path": self.p["gcode"]})
            self.send({"type": "start_print", "filename": "benchy_PLA.gcode"})
        self.assertGreaterEqual(len(fake.headers), 4)
        for method, path, h in fake.headers:
            self.assertEqual(header(h, "X-Api-Key"), "abcDEF123", "%s %s" % (method, path))

    def test_no_key_no_header(self):
        with FakeMoonraker() as fake:
            self.point_at(fake)
            self.send({"type": "printer"})
        self.assertTrue(fake.headers)
        for _m, _p, h in fake.headers:
            self.assertIsNone(header(h, "X-Api-Key"))

    def test_bad_key_refused(self):
        self.send({"type": "set_option", "key": "moonraker_api_key", "value": "good"})
        for bad in ("ab c", "ab\ncd", "ab\r\nX-Evil: 1", "k" * 257, "caf\u00e9"):
            items = self.send({"type": "set_option", "key": "moonraker_api_key", "value": bad})
            self.assertEqual(of_type(items, "notice")[0]["level"], "warn", bad)
            self.assertFalse(of_type(items, "settings"), bad)
            self.assertEqual(self.saved()["moonraker_api_key"], "good", bad)

    def test_clean_settings_resets_bad_saved_key(self):
        data = {"folders": [self.root], "favorites": [self.p["bin_stl"]], "printer_ip": "192.0.2.5",
                "moonraker_api_key": "bad key"}
        out, extra, bad = self.lib.clean_settings(data)
        self.assertEqual(out["moonraker_api_key"], "")
        self.assertEqual(bad, ["moonraker_api_key"])
        self.assertEqual(out["folders"], [self.root])
        self.assertEqual(out["favorites"], [self.p["bin_stl"]])
        self.assertEqual(out["printer_ip"], "192.0.2.5")
        self.assertEqual(extra, {})

        self.write_settings(dict(data, moonraker_api_key="line\nbreak"))
        items = self.hello()
        s = of_type(items, "settings")[-1]["settings"]
        self.assertEqual(s["moonraker_api_key"], "")
        self.assertEqual(s["folders"], [self.root])
        self.assertEqual(s["favorites"], [self.p["bin_stl"]])
        self.assertTrue(any("moonraker_api_key" in n["text"] for n in of_type(items, "notice")), items)


# ---------------------------------------------------------------------------
# printer thumbnails in the history
# ---------------------------------------------------------------------------

class TestPrinterThumbs(V2Case):
    JOBS = [
        JOBS[0],                                               # benchy: .thumbs/benchy_PLA-300x300.png
        {"job_id": "3", "filename": "sub dir/vase.gcode", "status": "completed", "exists": True,
         "metadata": {"modified": 5.0, "thumbnails": [{"width": 300, "height": 300,
                                                      "relative_path": ".thumbs/vase-300x300.png"}]}},
        {"job_id": "4", "filename": "evil.gcode", "status": "completed",
         "metadata": {"thumbnails": [{"width": 9, "height": 9, "relative_path": "../../../etc/x.png"}]}},
        {"job_id": "5", "filename": "plain.gcode", "status": "cancelled", "metadata": {}},
    ]

    def fake(self):
        return FakeMoonraker(jobs=self.JOBS, files={
            ".thumbs/benchy_PLA-300x300.png": fixtures.PNG,
            "sub dir/.thumbs/vase-300x300.png": fixtures.tiny_png((1, 2, 3)),
        })

    def thumb_gets(self, fake):
        return [r for r in fake.requests if r[1].startswith("/server/files/gcodes/")]

    def test_history_keys_and_exists(self):
        with self.fake() as fake:
            self.point_at(fake)
            jobs = of_type(self.send({"type": "history"}), "history")[0]["jobs"]
        hk = [j["hk"] for j in jobs]
        self.assertRegex(hk[0], r"^[0-9a-f]{20}$")
        self.assertRegex(hk[1], r"^[0-9a-f]{20}$")
        self.assertNotEqual(hk[0], hk[1])
        self.assertEqual(hk[2], "", "a thumbnail path leaving the gcodes folder must get no key")
        self.assertEqual(hk[3], "")
        self.assertEqual([j["exists"] for j in jobs], [False, True, False, False])

    def test_thumbs_fetched_then_cached(self):
        with self.fake() as fake:
            self.point_at(fake)
            jobs = of_type(self.send({"type": "history"}), "history")[0]["jobs"]
            keys = [jobs[0]["hk"], jobs[1]["hk"], "0" * 20, "nothex"]
            items = self.send({"type": "printer_thumbs", "keys": keys})
            got = {h["k"]: h["url"] for h in of_type(items, "hthumb")}
            self.assertEqual(len(of_type(items, "hthumb")), 4, "one reply per key")
            self.assertEqual(got[keys[0]], "data:image/png;base64," + base64.b64encode(fixtures.PNG).decode())
            self.assertEqual(base64.b64decode(got[keys[1]].split(",", 1)[1]), fixtures.tiny_png((1, 2, 3)))
            self.assertIsNone(got["0" * 20])
            self.assertIsNone(got["nothex"])
            gets = self.thumb_gets(fake)
            self.assertEqual(len(gets), 2)
            self.assertIn("/server/files/gcodes/sub%20dir/.thumbs/vase-300x300.png", [g[1] for g in gets])

            items = self.send({"type": "printer_thumbs", "keys": keys[:2]})
            again = {h["k"]: h["url"] for h in of_type(items, "hthumb")}
            self.assertEqual(again[keys[0]], got[keys[0]])
            self.assertEqual(again[keys[1]], got[keys[1]])
            self.assertEqual(len(self.thumb_gets(fake)), 2, "second time should come from the cache")

    def test_missing_printer_picture_gives_null_and_others_still_load(self):
        jobs = [dict(self.JOBS[1], metadata={"thumbnails": [{"width": 1, "height": 1,
                                                             "relative_path": ".thumbs/gone.png"}]}),
                JOBS[0]]
        with FakeMoonraker(jobs=jobs, files={".thumbs/benchy_PLA-300x300.png": fixtures.PNG}) as fake:
            self.point_at(fake)
            hist = of_type(self.send({"type": "history"}), "history")[0]["jobs"]
            items = self.send({"type": "printer_thumbs", "keys": [hist[0]["hk"], hist[1]["hk"]]})
        got = {h["k"]: h["url"] for h in of_type(items, "hthumb")}
        self.assertIsNone(got[hist[0]["hk"]])
        self.assertTrue(got[hist[1]["hk"]].startswith("data:image/png;base64,"))


# ---------------------------------------------------------------------------
# model sizes
# ---------------------------------------------------------------------------

class TestSaveDims(V2Case):
    def info_file(self, k):
        return os.path.join(self.storage, "thumbs", k + ".json")

    def test_saved_and_sent_with_thumb(self):
        self.add_root()
        path = self.p["bin_stl"]
        k = self.key(path)
        self.send({"type": "save_dims", "k": k, "dims": [10.04, 20, 5.06]})
        with open(self.info_file(k), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"dims": [10.0, 20.0, 5.1]})
        th = [t for t in of_type(self.send({"type": "thumb", "path": path, "k": k}), "thumb") if t["k"] == k]
        self.assertEqual(len(th), 1)
        self.assertEqual(th[0]["info"]["dims"], [10.0, 20.0, 5.1])

    def test_keeps_other_info(self):
        self.add_root()
        k = self.key(self.p["bin_stl"])
        os.makedirs(os.path.dirname(self.info_file(k)), exist_ok=True)
        with open(self.info_file(k), "w", encoding="utf-8") as f:
            json.dump({"other": 1}, f)
        self.send({"type": "save_dims", "k": k, "dims": [1, 2, 3]})
        with open(self.info_file(k), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"other": 1, "dims": [1.0, 2.0, 3.0]})

    def test_bad_dims_rejected(self):
        self.add_root()
        k = self.key(self.p["bin_stl"])
        for dims in ([float("nan"), 1, 1], [1, float("inf"), 1], [-1, 1, 1], [1, 2], "1,2,3",
                     ["a", 1, 1], [1, 2, 200000], None):
            items = self.send({"type": "save_dims", "k": k, "dims": dims})
            self.assertFalse(of_type(items, "error"), (dims, items))
            self.assertFalse(os.path.exists(self.info_file(k)), dims)
        self.send({"type": "save_dims", "k": "../../evil", "dims": [1, 2, 3]})
        self.assertFalse(os.path.exists(os.path.join(self.storage, "evil.json")))


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------

class TestSettingsV2(V2Case):
    def test_sort_printed_accepted(self):
        items = self.send({"type": "set_option", "key": "sort", "value": "printed"})
        self.assertEqual(of_type(items, "settings")[-1]["settings"]["sort"], "printed")
        self.assertEqual(self.saved()["sort"], "printed")
        self.assertEqual(self.lib.clean_settings({"sort": "printed"})[0]["sort"], "printed")

    def test_old_010_settings_file_loads_intact(self):
        old = {"folders": [self.root], "favorites": [self.p["bin_stl"], self.p["gcode"]],
               "printer_ip": "192.0.2.5"}
        self.write_settings(old)
        items = self.hello()
        self.assertFalse([n for n in of_type(items, "notice") if n["level"] == "warn"], items)
        s = of_type(items, "settings")[-1]["settings"]
        for k, v in old.items():
            self.assertEqual(s[k], v)
        self.assertEqual(s["moonraker_api_key"], "")
        self.assertEqual(s["sort"], "newest")
        self.assertIs(s["stl_thumbs"], True)
        self.assertEqual(of_type(items, "scan_done")[-1]["count"], len(fixtures.MODEL_KEYS))
        self.send({"type": "set_option", "key": "stl_thumbs", "value": False})
        saved = self.saved()
        for k, v in old.items():
            self.assertEqual(saved[k], v)
        self.assertIs(saved["stl_thumbs"], False)


if __name__ == "__main__":
    unittest.main()
