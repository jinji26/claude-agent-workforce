"""Checks the JavaScript inside both plugin pages.

  python3 orca-library-plugin/tests/check_js.py              syntax of every <script>, parseSTL on test STLs,
                                                             and looseStem on Orca-style file names
  python3 orca-library-plugin/tests/check_js.py --bugfixes   known-bug checks (expected to fail until fixed)

Needs `node` on PATH. Exits non-zero if any check fails.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fixtures  # noqa: E402
from helpers import library, library_test  # noqa: E402

SCRIPT_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.S | re.I)

NODE_RUNNER = r"""
const fs = require('fs'), vm = require('vm');
const [fnFile, ...stls] = process.argv.slice(2);
const sandbox = {TextDecoder, DataView, Float32Array, Uint8Array};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(fnFile, 'utf8'), sandbox);
const out = {};
for (const p of stls) {
  const b = fs.readFileSync(p);
  const u8 = new Uint8Array(b.buffer, b.byteOffset, b.byteLength);
  try { const pos = sandbox.parseSTL(u8); out[p] = {tris: pos.length / 9, first: Array.from(pos.slice(0, 9))}; }
  catch (e) { out[p] = {error: String(e && e.message || e)}; }
}
process.stdout.write(JSON.stringify(out));
"""


LOOSE_RUNNER = r"""
const fs = require('fs'), vm = require('vm');
const [fnFile, namesFile] = process.argv.slice(2);
const sandbox = {};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(fnFile, 'utf8'), sandbox);
const out = {};
for (const n of JSON.parse(fs.readFileSync(namesFile, 'utf8'))) {
  try { out[n] = sandbox.looseStem(n); } catch (e) { out[n] = {error: String(e && e.message || e)}; }
}
process.stdout.write(JSON.stringify(out));
"""

# history file name -> the name looseStem should reduce it to
LOOSE_CASES = {
    "Benchy_plate_1_PLA_1h23m.gcode": "benchy",
    "part_0.2mm_PLA_2d3h4m": "part",
    "model.gcode.3mf": "model",
    "sub dir/Vase_PETG_45m.gcode": "vase",
    "C:\\prints\\Bracket_plate_2.gcode": "bracket",
    "cube 2.stl": "cube 2",              # a plain number is part of the name, not a print time
    "Gear-Box.stl": "gear box",
}


def extract_function(src, name):
    m = re.search(r"function\s+%s\s*\(" % re.escape(name), src)
    if not m:
        return None
    i = src.index("{", m.end())
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[m.start():j + 1]
    return None


class Checker:
    def __init__(self, tmp):
        self.tmp = tmp
        self.failed = 0

    def result(self, ok, label, detail=""):
        print("%s  %s%s" % ("PASS" if ok else "FAIL", label, ("\n      " + detail) if detail and not ok else ""))
        if not ok:
            self.failed += 1

    def run_parse(self, fn_src, stl_paths):
        fn_file = os.path.join(self.tmp, "parseSTL.js")
        runner = os.path.join(self.tmp, "runner.js")
        with open(fn_file, "w", encoding="utf-8") as f:
            f.write(fn_src)
        with open(runner, "w", encoding="utf-8") as f:
            f.write(NODE_RUNNER)
        r = subprocess.run(["node", runner, fn_file] + list(stl_paths), capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip())
        return json.loads(r.stdout)

    def run_loose(self, src, names):
        fn_file = os.path.join(self.tmp, "looseStem.js")
        names_file = os.path.join(self.tmp, "names.json")
        runner = os.path.join(self.tmp, "loose_runner.js")
        with open(fn_file, "w", encoding="utf-8") as f:
            f.write(src)
        with open(names_file, "w", encoding="utf-8") as f:
            json.dump(list(names), f)
        with open(runner, "w", encoding="utf-8") as f:
            f.write(LOOSE_RUNNER)
        r = subprocess.run(["node", runner, fn_file, names_file], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip())
        return json.loads(r.stdout)


def loose_stem_source(page):
    """looseStem plus what it uses (baseName, ORCA_TAIL), or None if any piece is missing."""
    parts = [extract_function(page, "baseName")]
    m = re.search(r"^const ORCA_TAIL\s*=.*;$", page, re.M)
    parts.append(m.group(0) if m else None)
    parts.append(extract_function(page, "looseStem"))
    return None if None in parts else "\n".join(parts)


def main(argv):
    if not shutil.which("node"):
        print("FAIL  node is not installed (needed for the JavaScript checks)")
        return 1
    tmp = tempfile.mkdtemp(prefix="orca-lib-js-")
    try:
        c = Checker(tmp)
        lib_page = library().PAGE
        stl = {
            "binary": (fixtures.binary_stl(12), 12),
            "binary, header starts with 'solid'": (fixtures.binary_stl(7, header=b"solid exported by a CAD tool"), 7),
            "ascii": (fixtures.ascii_stl(5), 5),
            "binary with 3 trailing bytes": (fixtures.binary_stl(6, trailing=b"\x00" * 3), 6),
        }
        paths = {}
        for i, (label, (data, _n)) in enumerate(stl.items()):
            paths[label] = fixtures.write(os.path.join(tmp, "stl%d.stl" % i), data)
        fn = extract_function(lib_page, "parseSTL")

        if "--bugfixes" in argv:
            print("Known-bug checks (expected to FAIL until fixed):")
            label = "binary with 3 trailing bytes"
            if fn is None:
                c.result(False, "parseSTL found in library.py")
            else:
                got = c.run_parse(fn, [paths[label]])[paths[label]]
                c.result(got.get("tris") == stl[label][1],
                         "parseSTL reads a %s (%d triangles)" % (label, stl[label][1]), "got %r" % got)
            return 1 if c.failed else 0

        print("Syntax (node --check):")
        for plugin, page in (("library.py", lib_page), ("library_test.py", library_test().PAGE)):
            scripts = SCRIPT_RE.findall(page)
            c.result(bool(scripts), "%s has <script> blocks" % plugin)
            for i, js in enumerate(scripts):
                p = os.path.join(tmp, "%s.%d.js" % (plugin.replace(".", "_"), i))
                with open(p, "w", encoding="utf-8") as f:
                    f.write(js)
                r = subprocess.run(["node", "--check", p], capture_output=True, text=True, timeout=30)
                c.result(r.returncode == 0, "%s script %d" % (plugin, i + 1), r.stderr.strip())

        print("parseSTL (node vm):")
        c.result(fn is not None, "parseSTL found in library.py")
        if fn is not None:
            want = [l for l in stl if l != "binary with 3 trailing bytes"]
            got = c.run_parse(fn, [paths[l] for l in want])
            for label in want:
                g = got[paths[label]]
                n = stl[label][1]
                ok = g.get("tris") == n
                if ok and label != "ascii":
                    ok = g["first"] == [0, 0, 0, 1, 0, 0, 0, 1, 0]
                c.result(ok, "%s STL -> %d triangles" % (label, n), "got %r" % g)

        print("looseStem (node vm):")
        src = loose_stem_source(lib_page)
        c.result(src is not None, "looseStem, baseName and ORCA_TAIL found in library.py")
        if src is not None:
            got = c.run_loose(src, LOOSE_CASES)
            for name, want in LOOSE_CASES.items():
                c.result(got.get(name) == want, "%r -> %r" % (name, want), "got %r" % (got.get(name),))
        print("%d check(s) failed." % c.failed if c.failed else "All JavaScript checks passed.")
        return 1 if c.failed else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
