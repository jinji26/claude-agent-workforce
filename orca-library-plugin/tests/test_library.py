"""Tests of the Library plugin's current behaviour. These should all pass."""

import base64
import json
import os
import struct
import time
import unittest

import fixtures
from fake_moonraker import FakeMoonraker
from helpers import EngineCase, library, library_test, of_type, pump

import orca


class LibraryCase(EngineCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "models")
        self.p = fixtures.build_library(self.root)

    def add_root(self, engine=None):
        items = self.send({"type": "add_folder", "path": self.root}, engine=engine)
        self.assertTrue(of_type(items, "scan_done"), items)
        return items

    def scanned(self, items):
        files = []
        for it in of_type(items, "scan_files"):
            files.extend(it["files"])
        return {f["p"]: f for f in files}


class TestModuleLoads(unittest.TestCase):
    def test_both_plugins_import_and_register(self):
        lib = library()
        lt = library_test()
        self.assertTrue(lib.PAGE.lstrip().startswith("<!doctype html>"))
        self.assertIn("<script>", lt.PAGE)
        lib.LibraryPlugin().register_capabilities()
        self.assertIn(lib.LibraryPage, orca.capabilities)
        self.assertEqual(lib.LibraryPage().get_name(), "Library")


class TestPollBridge(LibraryCase):
    def test_page_poll_returns_batch_via_post_message(self):
        lib = self.lib
        page = lib.LibraryPage()
        old = lib.ENGINE
        lib.ENGINE = self.engine
        try:
            page.on_message("not a dict")       # ignored
            page.on_message({"type": "hello"})
            end = time.time() + 5
            got = []
            while time.time() < end:
                page.on_message({"type": "poll"})
                got.extend(page.messages[-1]["items"])
                if of_type(got, "scan_done"):
                    break
                time.sleep(0.02)
        finally:
            lib.ENGINE = old
        self.assertTrue(all(m["type"] == "batch" for m in page.messages))
        self.assertTrue(of_type(got, "settings"))
        self.assertTrue(of_type(got, "scan_done"))


class TestScan(LibraryCase):
    def test_finds_models_nested_unicode_and_filters_extensions(self):
        files = self.scanned(self.add_root())
        expected = {self.p[k] for k in fixtures.MODEL_KEYS}
        self.assertEqual(set(files), expected)
        for skip in ("txt", "hidden", "skipped"):
            self.assertNotIn(self.p[skip], files)

    def test_file_entries_have_kind_size_folder_and_key(self):
        files = self.scanned(self.add_root())
        a = files[self.p["ascii_stl"]]
        self.assertEqual(a["t"], "stl")                       # upper-case .STL
        self.assertEqual(a["n"], "ascii.STL")
        self.assertEqual(a["d"], os.path.join("parts", "nested", "deeper"))
        self.assertEqual(a["r"], self.root)
        self.assertEqual(a["s"], os.path.getsize(self.p["ascii_stl"]))
        self.assertRegex(a["k"], r"^[0-9a-f]{20}$")
        self.assertEqual(files[self.p["gco"]]["t"], "gcode")
        self.assertEqual(files[self.p["min_3mf"]]["t"], "3mf")
        u = files[self.p["unicode"]]
        self.assertEqual(u["n"], "星 test.stl")
        self.assertEqual(u["d"], "Modèles")

    def test_hello_resends_cached_files(self):
        self.add_root()
        items = self.hello()
        done = of_type(items, "scan_done")
        self.assertEqual(done[-1]["count"], len(fixtures.MODEL_KEYS))
        self.assertEqual(len(self.scanned(items)), len(fixtures.MODEL_KEYS))

    def test_hello_with_no_folders(self):
        items = self.hello()
        self.assertEqual(of_type(items, "scan_done")[-1]["count"], 0)
        self.assertTrue(of_type(items, "suggestions"))
        s = of_type(items, "settings")[-1]
        self.assertEqual(s["settings"]["folders"], [])
        self.assertEqual(s["storage"], self.storage)

    def test_missing_root_gives_notice(self):
        self.add_root()
        import shutil
        shutil.rmtree(self.root)
        items = self.send({"type": "rescan"})
        self.assertTrue(any("Can't open" in n["text"] for n in of_type(items, "notice")))
        self.assertEqual(of_type(items, "scan_done")[-1]["count"], 0)

    def test_remove_folder_rescans_empty(self):
        self.add_root()
        items = self.send({"type": "remove_folder", "path": self.root})
        self.assertEqual(of_type(items, "settings")[-1]["settings"]["folders"], [])
        self.assertEqual(of_type(items, "scan_done")[-1]["count"], 0)


class TestAddFolder(LibraryCase):
    def test_relative_path_warns(self):
        items = self.send({"type": "add_folder", "path": "models"})
        self.assertEqual(of_type(items, "notice")[0]["level"], "warn")
        self.assertFalse(of_type(items, "settings"))

    def test_missing_folder_reported_then_created(self):
        new = os.path.join(self.tmp, "new prints")
        items = self.send({"type": "add_folder", "path": new})
        self.assertEqual(of_type(items, "folder_missing")[0]["path"], new)
        self.assertFalse(os.path.exists(new))
        items = self.send({"type": "add_folder", "path": new, "create": True})
        self.assertTrue(os.path.isdir(new))
        self.assertIn(new, of_type(items, "settings")[-1]["settings"]["folders"])

    def test_duplicate_folder_not_added_twice(self):
        self.add_root()
        items = self.send({"type": "add_folder", "path": self.root + os.sep})
        self.assertTrue(any("already" in n["text"] for n in of_type(items, "notice")))
        with open(os.path.join(self.storage, "library_settings.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["folders"], [self.root])


class TestSettings(LibraryCase):
    def saved(self):
        with open(os.path.join(self.storage, "library_settings.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_favorite_toggle_persists_across_engines(self):
        self.add_root()
        path = self.p["unicode"]
        items = self.send({"type": "toggle_fav", "path": path})
        self.assertEqual(of_type(items, "settings")[-1]["settings"]["favorites"], [path])
        self.assertEqual(self.saved()["favorites"], [path])
        e2 = self.new_engine()
        items = self.hello(engine=e2)
        self.assertEqual(of_type(items, "settings")[-1]["settings"]["favorites"], [path])
        items = self.send({"type": "toggle_fav", "path": path}, engine=e2)
        self.assertEqual(of_type(items, "settings")[-1]["settings"]["favorites"], [])
        self.assertEqual(self.saved()["favorites"], [])

    def test_printer_ip_is_cleaned_and_saved(self):
        items = self.send({"type": "set_option", "key": "printer_ip", "value": " http://printer.local:7125/ "})
        self.assertEqual(of_type(items, "settings")[-1]["settings"]["printer_ip"], "printer.local:7125")
        self.assertEqual(self.saved()["printer_ip"], "printer.local:7125")

    def test_bad_printer_ip_rejected(self):
        self.send({"type": "set_option", "key": "printer_ip", "value": "192.0.2.10"})
        items = self.send({"type": "set_option", "key": "printer_ip", "value": "not an; address"})
        self.assertEqual(of_type(items, "notice")[0]["level"], "warn")
        self.assertEqual(self.saved()["printer_ip"], "192.0.2.10")

    def test_sort_and_stl_thumbs(self):
        self.send({"type": "set_option", "key": "sort", "value": "name"})
        self.send({"type": "set_option", "key": "sort", "value": "bogus"})
        self.send({"type": "set_option", "key": "stl_thumbs", "value": 0})
        self.send({"type": "set_option", "key": "unknown", "value": 1})
        s = self.saved()
        self.assertEqual(s["sort"], "name")
        self.assertIs(s["stl_thumbs"], False)
        self.assertNotIn("unknown", s)

    def test_settings_load_ignores_unknown_keys(self):
        self.write_settings({"folders": [self.root], "sort": "size", "evil": 1})
        items = self.hello()
        s = of_type(items, "settings")[-1]["settings"]
        self.assertEqual(s["sort"], "size")
        self.assertNotIn("evil", s)
        self.assertEqual(of_type(items, "scan_done")[-1]["count"], len(fixtures.MODEL_KEYS))

    def test_broken_settings_json_falls_back_to_defaults(self):
        with open(os.path.join(self.storage, "library_settings.json"), "w") as f:
            f.write("{not json")
        items = self.hello()
        self.assertTrue(any(n["level"] == "warn" for n in of_type(items, "notice")))
        self.assertEqual(of_type(items, "settings")[-1]["settings"]["folders"], [])


class TestThumbs(LibraryCase):
    def key(self, path):
        return self.lib.file_key(path, os.stat(path))

    def thumb(self, name):
        path = self.p[name]
        k = self.key(path)
        items = self.send({"type": "thumb", "path": path, "k": k})
        return k, of_type(items, "thumb")

    def test_3mf_plate_png(self):
        self.add_root()
        k, th = self.thumb("png_3mf")
        self.assertEqual(len(th), 1)
        self.assertEqual(th[0]["k"], k)
        self.assertEqual(th[0]["url"], "data:image/png;base64," + base64.b64encode(fixtures.PNG).decode())
        self.assertTrue(os.path.isfile(os.path.join(self.storage, "thumbs", k + ".png")))
        k2, again = self.thumb("png_3mf")      # served from the cache
        self.assertEqual(again[0]["url"], th[0]["url"])

    def test_gcode_png_picks_biggest_and_reads_info(self):
        self.add_root()
        k, th = self.thumb("gcode")
        self.assertEqual(len(th), 1)
        self.assertEqual(th[0]["url"], "data:image/png;base64," + base64.b64encode(fixtures.PNG).decode())
        info = th[0]["info"]
        self.assertEqual(info["filament"], "PLA")
        self.assertEqual(info["grams"], "12.34")
        self.assertEqual(info["layer"], "0.2")
        self.assertTrue(info["time"].startswith("1h"))
        k, cached = self.thumb("gcode")
        self.assertEqual(cached[0]["info"], info)

    def test_stl_asks_page_to_render(self):
        self.add_root()
        k, th = self.thumb("bin_stl")
        self.assertEqual(th, [{"type": "thumb", "k": k, "url": None, "info": None, "render": True}])

    def test_gcode_without_png_remembered_as_none(self):
        self.add_root()
        k, th = self.thumb("gcode_qoi")
        self.assertIsNone(th[0]["url"])
        self.assertFalse(th[0]["render"])
        self.assertTrue(os.path.isfile(os.path.join(self.storage, "thumbs", k + ".none")))
        k, again = self.thumb("gcode_qoi")
        self.assertIsNone(again[0]["url"])

    def test_save_thumb_and_clear(self):
        self.add_root()
        k = self.key(self.p["bin_stl"])
        url = "data:image/png;base64," + base64.b64encode(fixtures.PNG).decode()
        self.send({"type": "save_thumb", "k": k, "url": url})
        self.send({"type": "save_thumb", "k": "../../evil", "url": url})   # bad key ignored
        self.send({"type": "save_thumb", "k": k[:-1] + "0", "url": "data:text/html;base64,AAAA"})
        d = os.path.join(self.storage, "thumbs")
        self.assertEqual(os.listdir(d), [k + ".png"])
        k2, th = self.thumb("bin_stl")
        self.assertEqual(th[0]["url"], url)
        items = self.send({"type": "clear_thumbs"})
        self.assertIn("Cleared 1", of_type(items, "notice")[0]["text"])
        self.assertEqual(os.listdir(d), [])


class TestMesh(LibraryCase):
    def mesh(self, name_or_path, req=1, purpose="view"):
        path = self.p.get(name_or_path, name_or_path)
        return self.send({"type": "mesh", "path": path, "req": req, "purpose": purpose})

    def joined(self, items):
        chunks = sorted(of_type(items, "mesh_chunk"), key=lambda c: c["i"])
        return b"".join(base64.b64decode(c["b64"]) for c in chunks)

    def test_stl_sent_as_raw_bytes(self):
        self.add_root()
        items = self.mesh("bin_stl")
        begin = of_type(items, "mesh_begin")[0]
        self.assertEqual(begin["kind"], "stl")
        with open(self.p["bin_stl"], "rb") as f:
            self.assertEqual(self.joined(items), f.read())
        self.assertEqual(len(of_type(items, "mesh_done")), 1)

    def test_3mf_sent_as_float32_triangles(self):
        self.add_root()
        items = self.mesh("prod_3mf", req=2)
        begin = of_type(items, "mesh_begin")[0]
        self.assertEqual(begin["kind"], "f32")
        raw = self.joined(items)
        self.assertEqual(len(raw), 16 * 9 * 4)

    def test_outside_library_refused(self):
        self.add_root()
        outside = fixtures.write(os.path.join(self.tmp, "elsewhere", "x.stl"), fixtures.binary_stl(1))
        items = self.mesh(outside, req=3)
        self.assertEqual(len(of_type(items, "mesh_error")), 1)
        self.assertFalse(of_type(items, "mesh_chunk"))

    def test_gcode_has_no_view(self):
        self.add_root()
        items = self.mesh("gcode", req=4)
        self.assertIn("Only STL and 3MF", of_type(items, "mesh_error")[0]["error"])


class TestParsers(unittest.TestCase):
    def setUp(self):
        import tempfile
        import shutil
        self.lib = library()
        self.tmp = tempfile.mkdtemp(prefix="orca-lib-parse-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.p = fixtures.build_library(self.tmp)

    def test_read_3mf_minimal(self):
        arr, total, note = self.lib.read_3mf(self.p["min_3mf"])
        self.assertEqual(total, 4)
        self.assertEqual(len(arr), 4 * 9)
        self.assertEqual(note, "")

    def test_read_3mf_components_in_other_model_files(self):
        arr, total, note = self.lib.read_3mf(self.p["prod_3mf"])
        self.assertEqual(total, 16)             # (3 + 5) triangles, placed twice
        self.assertEqual(len(arr), 16 * 9)
        xs = arr[0::3]
        self.assertGreaterEqual(min(xs), 50.0)  # build transforms were applied
        self.assertGreaterEqual(max(xs), 110.0)  # component offset (+10) applied on top

    def test_read_3mf_thins_out_big_models(self):
        arr, total, note = self.lib.read_3mf(self.p["prod_3mf"], max_tris=4)
        self.assertEqual(total, 16)
        self.assertLess(len(arr), 16 * 9)
        self.assertIn("Simplified", note)

    def test_threemf_thumb(self):
        raw, fmt = self.lib.threemf_thumb(self.p["png_3mf"])
        self.assertEqual((raw, fmt), (fixtures.PNG, "png"))
        self.assertEqual(self.lib.threemf_thumb(self.p["min_3mf"]), (None, "png"))

    def test_gcode_extract(self):
        raw, fmt, info = self.lib.gcode_extract(self.p["gcode"])
        self.assertEqual(raw, fixtures.PNG)
        self.assertEqual(fmt, "png")
        self.assertEqual(info, {"time": "1h 2m 3s", "grams": "12.34", "filament": "PLA", "layer": "0.2"})

    def test_gcode_extract_metadata_in_tail_of_big_file(self):
        big = fixtures.gcode_with_png(fixtures.PNG)
        head, tail = big.split(b"; filament used", 1)
        data = head + b"G1 X1\n" * (700 * 1024) + b"; filament used" + tail
        path = fixtures.write(os.path.join(self.tmp, "big.gcode"), data)
        self.assertGreater(len(data), 3 * 1024 * 1024)
        raw, fmt, info = self.lib.gcode_extract(path)
        self.assertEqual(raw, fixtures.PNG)
        self.assertEqual(info["filament"], "PLA")
        self.assertEqual(info["grams"], "12.34")

    def test_gcode_extract_qoi_only(self):
        raw, fmt, info = self.lib.gcode_extract(self.p["gcode_qoi"])
        self.assertIsNone(raw)
        self.assertEqual(info["filament"], "PETG")

    def test_fixture_stls_are_well_formed(self):
        with open(self.p["bin_stl"], "rb") as f:
            data = f.read()
        n = struct.unpack_from("<I", data, 80)[0]
        self.assertEqual(84 + 50 * n, len(data))


class TestPrinter(LibraryCase):
    def point_at(self, fake):
        self.send({"type": "set_option", "key": "printer_ip", "value": fake.address})

    def test_no_address(self):
        items = self.send({"type": "printer"})
        p = of_type(items, "printer")[0]
        self.assertFalse(p["ok"])
        self.assertEqual(p["code"], "noip")

    def test_status(self):
        with FakeMoonraker() as fake:
            self.point_at(fake)
            items = self.send({"type": "printer"})
        p = of_type(items, "printer")[0]
        self.assertTrue(p["ok"], p)
        self.assertEqual(p["state"], "printing")
        self.assertEqual(p["file"], "benchy_PLA.gcode")
        self.assertEqual(p["progress"], 0.42)
        self.assertEqual(p["nozzle"], 215.3)
        self.assertEqual(p["bed_target"], 60.0)
        self.assertEqual(p["base"], "http://" + fake.address)
        self.assertTrue(fake.requests[0][1].startswith("/printer/objects/query?"))

    def test_history(self):
        with FakeMoonraker() as fake:
            self.point_at(fake)
            items = self.send({"type": "history"})
        h = of_type(items, "history")[0]
        self.assertTrue(h["ok"], h)
        self.assertEqual([j["file"] for j in h["jobs"]], ["benchy_PLA.gcode", "sub dir/vase.gcode"])
        self.assertEqual(h["jobs"][0]["status"], "completed")
        self.assertEqual(h["jobs"][0]["duration"], 3500.0)
        self.assertEqual(h["jobs"][1]["duration"], 600.0)   # falls back to total_duration

    def test_unauthorized_is_offline(self):
        with FakeMoonraker(mode="401") as fake:
            self.point_at(fake)
            items = self.send({"type": "printer"})
        p = of_type(items, "printer")[0]
        self.assertFalse(p["ok"])
        self.assertEqual(p["code"], "offline")
        self.assertIn("401", p["detail"])

    def test_slow_printer_times_out(self):
        with FakeMoonraker(mode="slow", delay=6.0) as fake:
            self.point_at(fake)
            t0 = time.time()
            items = self.send({"type": "printer"}, timeout=8)
            took = time.time() - t0
        p = of_type(items, "printer")[0]
        self.assertFalse(p["ok"])
        self.assertEqual(p["code"], "offline")
        self.assertLess(took, 5.5)

    def test_duplicate_printer_requests_coalesce(self):
        with FakeMoonraker() as fake:
            self.point_at(fake)
            self.engine.handle({"type": "printer"})
            self.engine.handle({"type": "printer"})
            items = pump(self.engine)
        self.assertEqual(len(of_type(items, "printer")), 1)


if __name__ == "__main__":
    unittest.main()
