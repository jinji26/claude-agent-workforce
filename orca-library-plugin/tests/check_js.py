"""Checks the JavaScript inside both plugin pages.

  python3 orca-library-plugin/tests/check_js.py              syntax of every <script>, and parseSTL on test STLs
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
        print("%d check(s) failed." % c.failed if c.failed else "All JavaScript checks passed.")
        return 1 if c.failed else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
