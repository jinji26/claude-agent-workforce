# /// script
# [tool.orcaslicer.plugin]
# name = "Library"
# description = "A Library tab for your STL, 3MF and G-code files: search, thumbnails, a 3D view, favorites, recently printed and printer status (Moonraker / ZMOD)."
# author = "James W (built with Claude)"
# version = "0.2.0"
# ///
"""Library: a file library tab for OrcaSlicer.

Adds a "Library" tab next to Prepare / Preview / Device.

Pages inside the tab
  * All files        every .stl / .3mf / .gcode under the folders you choose,
                     with search, type filter, sorting and thumbnails
  * Favorites        files you starred
  * Recently printed the printer's own print history (needs ZMOD / Moonraker)
  * Printer          temperatures and progress (needs ZMOD / Moonraker)
  * Settings         folders, printer address, options

How it is built
  * The page is plain HTML + JavaScript with its own small WebGL viewer, so it
    needs nothing downloaded.
  * All file and network work runs on background threads. The page asks for
    results with a short "poll" message, and the plugin answers only from
    on_message (Orca's UI thread), because the docs don't say whether
    post_message is safe to call from another thread.
  * Settings, favorites and thumbnail cache live in the plugin's own storage
    folder (orca.host.plugin.storage()). The plugin never moves, renames or
    deletes your model files.
"""

import base64
import collections
import hashlib
import json
import os
import posixpath
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from array import array
import xml.etree.ElementTree as ET

import orca

VERSION = "0.2.0"

MODEL_EXTS = {".stl": "stl", ".3mf": "3mf", ".gcode": "gcode", ".gco": "gcode", ".g": "gcode"}
SKIP_DIRS = {"$recycle.bin", "system volume information", "node_modules", "appdata",
             "windows", "program files", "program files (x86)", "programdata"}
MAX_FILES = 50000
MAX_VIEW_BYTES = 250 * 1024 * 1024      # biggest model file the 3D view will open
MAX_THUMB_RENDER_BYTES = 25 * 1024 * 1024  # biggest STL we draw a thumbnail for
MAX_TRIS = 500000                       # 3MF previews above this are thinned out
MAX_STL_TRIS = 1500000                  # binary STL previews above this are thinned out
CHUNK = 3 * 1024 * 1024 - 64 * 1024     # raw bytes per mesh message: a full chunk as base64
                                        # plus its JSON still fits in one POLL_BUDGET reply
POLL_BUDGET = 4 * 1024 * 1024           # rough size cap per poll reply
KEY_RE = re.compile(r"^[0-9a-f]{20}$")
THUMB_FILE_RE = re.compile(r"^([0-9a-f]{20})\.(png|jpg|json|none)$")
HTHUMB_FILE_RE = re.compile(r"^h_([0-9a-f]{20})\.(png|jpg)$")   # printer-side thumbnails
API_KEY_RE = re.compile(r"^[\x21-\x7e]{0,256}$")      # printable, no spaces: safe as a header
MAX_PRINTER_THUMB = 2 * 1024 * 1024
UPLOAD_CHUNK = 1024 * 1024              # bytes read from the G-code file per upload step
READY_STATES = ("standby", "complete", "cancelled", "error")   # printer states that may start a print
GCODE_TAIL = 1024 * 1024                # bytes read from the end of a G-code file for its info
# Windows file attributes of OneDrive "online-only" placeholders: OFFLINE, RECALL_ON_OPEN,
# RECALL_ON_DATA_ACCESS. Opening such a file makes Windows download it, so we leave it alone.
CLOUD_ATTRS = 0x1000 | 0x40000 | 0x400000
SORTS = ("newest", "name", "size", "folder", "printed")

DEFAULT_SETTINGS = {
    "folders": [],
    "favorites": [],
    "printer_ip": "",
    "moonraker_api_key": "",
    "stl_thumbs": True,
    "sort": "newest",
}

CREATE_NO_WINDOW = 0x08000000


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def norm_path(p):
    p = (p or "").strip().strip('"').strip("'")
    if not p:
        return ""
    p = os.path.expandvars(os.path.expanduser(p))
    return os.path.normpath(p)


def same_path(a, b):
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def is_under(path, folder):
    p = os.path.normcase(os.path.normpath(path))
    f = os.path.normcase(os.path.normpath(folder))
    return p == f or p.startswith(f.rstrip("\\/") + os.sep)


def file_key(path, st):
    raw = "%s|%d|%d" % (path, st.st_size, int(st.st_mtime))
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:20]


def data_url(raw, fmt):
    mime = "image/jpeg" if fmt == "jpg" else "image/png"
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))


def local(tag):
    return tag.rsplit("}", 1)[-1]


def attr(el, name):
    v = el.get(name)
    if v is not None:
        return v
    for k, val in el.attrib.items():
        if local(k) == name:
            return val
    return None


# ---------------- G-code --------------------------------------------------

THUMB_BEGIN = re.compile(r"^;\s*thumbnail(_PNG|_JPG)?\s+begin\s+(\d+)\s*x\s*(\d+)", re.I)
THUMB_END = re.compile(r"^;\s*thumbnail(_PNG|_JPG)?\s+end", re.I)
GC_TIME = re.compile(
    r";\s*(?:estimated printing time \(normal mode\)|total estimated time|model printing time)\s*[:=]\s*([^\n;]+)", re.I)
GC_GRAMS = re.compile(r";\s*(?:total\s+)?filament used \[g\]\s*=\s*([0-9.]+)", re.I)
GC_TYPE = re.compile(r";\s*filament_type\s*=\s*([^\n]+)", re.I)
GC_LAYER = re.compile(r";\s*layer_height\s*=\s*([0-9.]+)", re.I)


def gcode_extract(path):
    """Return (thumb_bytes, fmt, info) from a G-code file's comments."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(3 * 1024 * 1024)
        tail = b""
        if size > len(head):
            f.seek(max(len(head), size - GCODE_TAIL))
            tail = f.read()
    text = head.decode("utf-8", "replace")
    best = None
    cur = None
    for line in text.splitlines():
        if cur is None:
            m = THUMB_BEGIN.match(line)
            if m:
                fmt = "jpg" if (m.group(1) or "").upper() == "_JPG" else "png"
                cur = {"fmt": fmt, "area": int(m.group(2)) * int(m.group(3)), "data": []}
        else:
            if THUMB_END.match(line):
                if best is None or cur["area"] > best["area"]:
                    best = cur
                cur = None
            else:
                cur["data"].append(line.lstrip("; ").strip())
    raw = None
    fmt = "png"
    if best:
        try:
            raw = base64.b64decode("".join(best["data"]))
            fmt = best["fmt"]
        except Exception:  # noqa: BLE001
            raw = None
    both = text + "\n" + tail.decode("utf-8", "replace")
    info = {}
    m = GC_TIME.search(both)
    if m:
        info["time"] = m.group(1).strip()
    m = GC_GRAMS.search(both)
    if m:
        info["grams"] = m.group(1).strip()
    m = GC_TYPE.search(both)
    if m:
        info["filament"] = m.group(1).strip()[:60]
    m = GC_LAYER.search(both)
    if m:
        info["layer"] = m.group(1).strip()
    return raw, fmt, info


# ---------------- 3MF -----------------------------------------------------

def threemf_thumb(path):
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        lower = {n.lower(): n for n in names}
        order = ["metadata/plate_1.png", "metadata/thumbnail.png", "metadata/plate_1_small.png"]
        pick = None
        for o in order:
            if o in lower:
                pick = lower[o]
                break
        if pick is None:
            for n in names:
                nl = n.lower()
                if nl.endswith(".png") and ("thumbnail" in nl or nl.startswith("metadata/")):
                    pick = n
                    break
        if pick is None:
            for n in names:
                if n.lower().endswith((".jpg", ".jpeg")) and "thumbnail" in n.lower():
                    pick = n
                    break
        if pick is None:
            return None, "png"
        info = z.getinfo(pick)
        if info.file_size > 8 * 1024 * 1024:
            return None, "png"
        fmt = "jpg" if pick.lower().endswith((".jpg", ".jpeg")) else "png"
        return z.read(pick), fmt


def compose(a, b):
    """3MF row-vector transforms (12 numbers): apply a, then b."""
    if a is None:
        return b
    if b is None:
        return a
    r = [0.0] * 12
    for i in range(4):
        for j in range(3):
            s = a[i * 3] * b[j] + a[i * 3 + 1] * b[3 + j] + a[i * 3 + 2] * b[6 + j]
            if i == 3:
                s += b[9 + j]
            r[i * 3 + j] = s
    return r


def parse_tf(s):
    if not s:
        return None
    try:
        vals = [float(x) for x in s.split()]
    except ValueError:
        return None
    return vals if len(vals) == 12 else None


def parse_model(fobj):
    objects = {}
    build = []
    cur = None
    parent = None                 # the open <vertices> / <triangles> element
    done = 0                      # finished children of `parent` not yet detached
    names = {}                    # tag -> local name, so namespaced tags are split once
    for event, el in ET.iterparse(fobj, events=("start", "end")):
        tag = names.get(el.tag)
        if tag is None:
            tag = names[el.tag] = local(el.tag)
        if event == "start":
            if tag == "vertex":
                if cur is not None:
                    g = el.get
                    cur["v"].extend((float(g("x", 0)), float(g("y", 0)), float(g("z", 0))))
            elif tag == "triangle":
                if cur is not None:
                    g = el.get
                    cur["t"].extend((int(g("v1", 0)), int(g("v2", 0)), int(g("v3", 0))))
            elif tag in ("vertices", "triangles"):
                parent = el
                done = 0
            elif tag == "object":
                cur = {"v": array("f"), "t": array("i"), "c": []}
                objects[el.get("id")] = cur
            elif tag == "component" and cur is not None:
                cur["c"].append((attr(el, "objectid"), parse_tf(attr(el, "transform")), attr(el, "path")))
            elif tag == "item":
                build.append((attr(el, "objectid"), parse_tf(attr(el, "transform")), attr(el, "path")))
        else:
            if tag in ("vertex", "triangle"):
                # Detach finished children now and then, so a big mesh doesn't keep millions
                # of (empty) Elements alive inside <vertices> / <triangles>.
                done += 1
                if done >= 4096 and parent is not None:
                    parent.clear()
                    done = 0
                continue
            if tag in ("vertices", "triangles"):
                parent = None
            elif tag == "object":
                cur = None
            if tag in ("vertices", "triangles", "component", "item", "object"):
                el.clear()
    return objects, build


BLOCK = 4096 * 3                          # vertex / corner numbers handled per step (keeps temp lists small)


def transform_verts(v, m):
    """Apply a 3MF row-vector transform (12 numbers) to a flat float32 x,y,z array."""
    m0, m1, m2, m3, m4, m5, m6, m7, m8, m9, m10, m11 = m
    out = array("f")
    for s in range(0, len(v), BLOCK):
        blk = v[s:s + BLOCK]
        out.extend([c for x, y, z in zip(blk[0::3], blk[1::3], blk[2::3])
                    for c in (x * m0 + y * m3 + z * m6 + m9,
                              x * m1 + y * m4 + z * m7 + m10,
                              x * m2 + y * m5 + z * m8 + m11)])
    return out


def gather_tris(tv, t, stride, out):
    """Append the corners of every `stride`-th triangle of index array t to float32 array out.

    Triangles that point past the end of the vertex list are skipped."""
    nv = len(tv) // 3
    n = len(t) // 3 * 3
    if stride > 1:
        step = 3 * stride
        a, b, c = t[0:n:step], t[1:n:step], t[2:n:step]
        t = array("i", [i for tri in zip(a, b, c) for i in tri])
        n = len(t)
    if not n:
        return
    vb = tv.tobytes()
    if min(t) >= 0 and max(t) < nv:
        for s in range(0, n, BLOCK):
            out.frombytes(b"".join([vb[i * 12:i * 12 + 12] for i in t[s:s + BLOCK]]))
        return
    for s in range(0, n, BLOCK):
        blk = t[s:s + BLOCK]
        out.frombytes(b"".join([vb[i * 12:i * 12 + 12] for tri in zip(blk[0::3], blk[1::3], blk[2::3])
                                if 0 <= tri[0] < nv and 0 <= tri[1] < nv and 0 <= tri[2] < nv for i in tri]))


def read_3mf(path, max_tris=MAX_TRIS):
    """Flatten a 3MF into one float32 array of triangle corners (x,y,z * 3 per tri)."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        lower = {n.lower(): n for n in names}
        root = None
        try:
            rels = z.read(lower.get("_rels/.rels", "_rels/.rels")).decode("utf-8", "replace")
            for m in re.finditer(r"<Relationship\b[^>]*>", rels):
                tag = m.group(0)
                if "3dmodel" in tag:
                    t = re.search(r'Target="([^"]+)"', tag)
                    if t:
                        root = t.group(1).lstrip("/")
                        break
        except KeyError:
            pass
        if not root or root.lower() not in lower:
            root = "3D/3dmodel.model"
        models = {}

        def get_model(name):
            name = (name or root).lstrip("/")
            real = lower.get(name.lower())
            if real is None:
                return {}, []
            if real not in models:
                with z.open(real) as f:
                    models[real] = parse_model(f)
            return models[real]

        objects, build = get_model(root)
        if not build:  # no build section: show every object once
            build = [(oid, None, None) for oid in objects]

        def count(model, oid, depth):
            if depth > 16:
                return 0
            o = get_model(model)[0].get(oid)
            if not o:
                return 0
            n = len(o["t"]) // 3
            for cid, _ctf, cpath in o["c"]:
                n += count(cpath or model, cid, depth + 1)
            return n

        total = sum(count(p or root, oid, 0) for oid, _tf, p in build)
        stride = max(1, -(-total // max_tris)) if total else 1
        out = array("f")

        def emit(model, oid, tf, depth):
            if depth > 16:
                return
            o = get_model(model)[0].get(oid)
            if not o:
                return
            v, t = o["v"], o["t"]
            if len(t):
                tv = transform_verts(v, tf) if tf is not None else v
                gather_tris(tv, t, stride, out)
            for cid, ctf, cpath in o["c"]:
                emit(cpath or model, cid, compose(ctf, tf), depth + 1)

        for oid, tf, p in build:
            emit(p or root, oid, tf, 0)
    note = ""
    if stride > 1:
        note = "Simplified preview: showing about 1 in %d triangles of %d." % (stride, total)
    if sys.byteorder == "big":
        out.byteswap()
    return out, total, note


def stl_binary_count(raw):
    """Triangle count if raw looks like a binary STL (trailing bytes allowed), else None."""
    if len(raw) < 84:
        return None
    n = int.from_bytes(raw[80:84], "little")
    if 84 + n * 50 > len(raw):
        return None
    head = bytes(raw[:1024])
    if head[:5].lower() == b"solid" and b"facet" in head and \
            all(32 <= c < 127 or c in (9, 10, 13) for c in head):
        return None               # an ASCII STL whose byte count happens to fit
    return n


def thin_stl(raw, max_tris=MAX_STL_TRIS):
    """Big binary STL -> (bytes, note). Keeps every k-th triangle and writes a valid
    binary STL with the corrected count; smaller or ASCII files come back unchanged."""
    n = stl_binary_count(raw)
    if n is None or n <= max_tris:
        return raw, ""
    k = -(-n // max_tris)
    keep = -(-n // k)
    mv = memoryview(raw)
    body = b"".join([mv[o:o + 50] for o in range(84, 84 + n * 50, 50 * k)])
    out = bytes(raw[:80]) + keep.to_bytes(4, "little") + body
    return out, "Showing a simplified preview: about 1 in %d of %d triangles." % (k, n)


def _str_list(v):
    if not isinstance(v, list):
        return None
    return [x for x in v if isinstance(x, str) and x]


SETTING_CHECKS = {
    "folders": _str_list,
    "favorites": _str_list,
    "printer_ip": lambda v: v if isinstance(v, str) else None,
    "moonraker_api_key": lambda v: v.strip() if isinstance(v, str) and API_KEY_RE.match(v.strip()) else None,
    "stl_thumbs": lambda v: v if isinstance(v, bool) else None,
    "sort": lambda v: v if isinstance(v, str) and v in SORTS else None,
}


def clean_settings(data):
    """Type-check loaded settings: bad values fall back to the default per key.

    Returns (settings, unknown_keys, names_of_reset_keys). Unknown keys (maybe from a newer
    version) aren't used or sent to the page, but are written back when settings are saved."""
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    extra = {}
    bad = []
    for k, v in data.items():
        check = SETTING_CHECKS.get(k)
        if check is None:
            extra[k] = v
            continue
        good = check(v)
        if good is None:
            bad.append(k)
        else:
            out[k] = good
    return out, extra, bad


def walk_files(root):
    """Like os.walk (top-down, sub-folders in name order, links to folders not followed),
    but yields (folder, [DirEntry of the non-folder entries]) so the caller can use
    DirEntry.stat(), which needs no extra disk access on Windows. Hidden folders (".name")
    and SKIP_DIRS are left out; folders that can't be listed are skipped."""
    stack = [root]
    while stack:
        top = stack.pop()
        files, subdirs = [], []
        try:
            with os.scandir(top) as it:
                for ent in it:
                    try:
                        is_dir = ent.is_dir()
                    except OSError:
                        is_dir = False
                    if not is_dir:
                        files.append(ent)
                        continue
                    name = ent.name
                    if name.startswith(".") or name.lower() in SKIP_DIRS:
                        continue
                    try:
                        link = ent.is_symlink() or (hasattr(ent, "is_junction") and ent.is_junction())
                    except OSError:
                        link = True
                    if not link:
                        subdirs.append(name)
        except OSError:
            continue
        yield top, files
        for name in sorted(subdirs, reverse=True):
            stack.append(os.path.join(top, name))


# --------------------------------------------------------------------------
# the library engine (shared by the page; runs work on background threads)
# --------------------------------------------------------------------------

class FileChangedError(Exception):
    """A file got shorter while it was being sent to the printer."""


class Engine:
    def __init__(self):
        self.lock = threading.RLock()
        self.out = collections.deque()
        self.q_main = queue.Queue()   # settings, viewer meshes, actions
        self.q_bulk = queue.Queue()   # scanning, thumbnails
        self.q_net = queue.Queue()    # printer
        self.q_dialog = queue.Queue()  # folder picker (it waits for you, so it gets its own worker)
        self.started = False
        self.start_error = ""
        self.supervisor = None
        self.workers = {}
        self.worker_threads = {}      # queue name -> [(thread, its stop event)], from every run
        self.storage = None
        self.settings = json.loads(json.dumps(DEFAULT_SETTINGS))
        self.settings_loaded = False
        self.extra_settings = {}      # unknown keys from the settings file, kept when saving
        self.files = None
        self.truncated = False
        self.paths = set()
        self.busy = 0
        self.scans_pending = 0        # scans queued or running
        self.scan_running = False
        self.scan_sent = []           # files of the running scan already sent to the page
        self.thumb_queued = {}        # key -> number of page requests waiting for that thumb
        self.net_queued = set()
        self.page_gen = 0             # +1 on every hello: mesh work for an older page is dropped
        self.view_req = 0
        self.readers = collections.OrderedDict()  # mesh req -> pending reader, sent by drain()
        self.mesh_jobs = set()        # (page_gen, req) of mesh jobs queued or running
        self.mesh_cancelled = set()   # of those, the ones the page cancelled
        self.printer_base = None
        self.uploading = False        # a G-code upload is queued or running
        self.hthumb_paths = {}        # printer thumbnail key -> path under the printer's gcodes folder
        self.stop = threading.Event()

    # ---- plumbing
    def emit(self, item):
        with self.lock:               # reentrant: callers may already hold it
            self.out.append(item)

    @staticmethod
    def item_size(it):
        """Rough JSON size of one reply item: every string counts, lists/dicts are measured."""
        n = 100
        for v in it.values():
            if isinstance(v, str):
                n += len(v) + 8
            elif isinstance(v, (list, dict)):
                try:
                    n += len(json.dumps(v))
                except (TypeError, ValueError):
                    n += 1000
            else:
                n += 24
        return n

    def drain(self):
        items = []
        used = 0
        while self.out:
            size = self.item_size(self.out[0])
            if items and used + size > POLL_BUDGET:
                break                 # an oversize item still goes, but alone
            items.append(self.out.popleft())
            used += size
        with self.lock:
            if not self.out:
                used = self.drain_meshes(items, used)
            busy = self.busy + len(self.out) + len(self.readers)
        return {"type": "batch", "items": items, "busy": busy, "error": self.start_error}

    def drain_meshes(self, items, used):
        """Add the next pieces of pending meshes to a reply (view requests first). Called with
        the lock held. Only encodes what fits, so a big model isn't held as base64 all at once."""
        order = sorted(self.readers, key=lambda r: self.readers[r]["purpose"] != "view")
        for req in order:
            rd = self.readers[req]
            while True:
                if rd["i"] < 0:
                    it = {"type": "mesh_begin", "req": req, "kind": rd["kind"], "chunks": rd["n"],
                          "bytes": len(rd["raw"]), "note": rd["note"]}
                    size = self.item_size(it)
                elif rd["i"] < rd["n"]:
                    size = 4 * (-(-min(CHUNK, len(rd["raw"]) - rd["i"] * CHUNK) // 3)) + 140
                    it = None
                else:
                    it = {"type": "mesh_done", "req": req}
                    size = 100
                if items and used + size > POLL_BUDGET:
                    return used
                if it is None:
                    i = rd["i"]
                    part = rd["raw"][i * CHUNK:(i + 1) * CHUNK]
                    it = {"type": "mesh_chunk", "req": req, "i": i, "b64": base64.b64encode(part).decode("ascii")}
                items.append(it)
                used += size
                if it["type"] == "mesh_done":
                    del self.readers[req]
                    break
                rd["i"] += 1
        return used

    def ensure_storage(self):
        if self.storage:
            return
        path = None
        try:
            path = str(orca.host.plugin.storage())
        except Exception:  # noqa: BLE001
            path = None
        if not path:
            base = os.environ.get("APPDATA") or os.path.expanduser("~")
            path = os.path.join(base, "OrcaSlicer", "orca_library_data")
        self.storage = path

    def running(self):
        sup = self.supervisor
        return self.started and not self.stop.is_set() and sup is not None and sup.is_alive()

    def start(self):
        """Called from the UI thread. Starts ONE supervisor thread, which starts the workers.

        Starts again if an earlier run was stopped (tab unloaded) or its threads died."""
        with self.lock:
            if self.running():
                return
            if self.stop.is_set():
                self.stop = threading.Event()   # old threads keep the old (set) event and exit
            stop = self.stop
            self.started = True
        self.ensure_storage()
        try:
            sup = threading.Thread(target=self.supervise, args=(stop,), name="library-supervisor", daemon=True)
            sup.start()
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.started = False
                self.supervisor = None
            self.start_error = ("The Library couldn't start its background work, so it can't list files. "
                                "Check that the plugin is allowed to use threads, then reopen the tab. "
                                "(%s: %s)" % (type(e).__name__, e))
            return
        with self.lock:
            self.supervisor = sup
        self.start_error = ""

    def supervise(self, stop):
        """Supervisor thread: starts the worker threads and restarts any that die."""
        queues = (("library-main", self.q_main), ("library-bulk", self.q_bulk),
                  ("library-net", self.q_net), ("library-dialog", self.q_dialog))
        while not stop.is_set():
            waiting_for_old = False
            for name, q in queues:
                with self.lock:
                    if stop.is_set():
                        break
                    alive = [(t, s) for t, s in self.worker_threads.get(name, []) if t.is_alive()]
                    self.worker_threads[name] = alive
                    if alive:
                        # Ours is running, or a worker from before the tab was reopened is
                        # finishing its last job: never two workers on one queue at once.
                        waiting_for_old = waiting_for_old or any(s is not stop for _t, s in alive)
                        continue
                # Start the thread without holding the lock (Thread.start() waits for the new
                # thread). Only this supervisor starts workers, so the queue is still ours alone.
                try:
                    t = threading.Thread(target=self.loop, args=(q, stop), name=name, daemon=True)
                    t.start()
                except Exception as e:  # noqa: BLE001
                    self.start_error = "Could not start background work (%s): %s" % (name, e)
                    continue
                with self.lock:
                    self.worker_threads.setdefault(name, []).append((t, stop))
            with self.lock:
                self.workers = {n: ts[-1][0] for n, ts in self.worker_threads.items() if ts}
            stop.wait(0.05 if waiting_for_old else 2.0)

    def put(self, which, job, *args):
        with self.lock:
            self.busy += 1
        {"main": self.q_main, "bulk": self.q_bulk, "net": self.q_net,
         "dialog": self.q_dialog}[which].put((job, args))

    def loop(self, q, stop=None):
        stop = stop or self.stop
        while not stop.is_set():
            try:
                job, args = q.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                getattr(self, "job_" + job)(*args)
            except Exception as e:  # noqa: BLE001
                self.emit({"type": "error", "job": job, "error": "%s: %s" % (type(e).__name__, e)})
            finally:
                with self.lock:
                    self.busy -= 1

    # ---- settings
    def settings_file(self):
        return os.path.join(self.storage, "library_settings.json")

    def load_settings(self):
        if self.settings_loaded:
            return
        self.settings_loaded = True
        try:
            with open(self.settings_file(), "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                clean, extra, bad = clean_settings(data)
                with self.lock:
                    self.settings = clean
                    self.extra_settings = extra
                if bad:
                    self.emit({"type": "notice", "level": "warn",
                               "text": "Some saved settings looked wrong and were reset: %s." % ", ".join(bad)})
            else:
                self.emit({"type": "notice", "level": "warn",
                           "text": "Settings file couldn't be read, so defaults are in use."})
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            self.emit({"type": "notice", "level": "warn",
                       "text": "Settings file couldn't be read, so defaults are in use (%s)." % e})

    def save_settings(self):
        os.makedirs(self.storage, exist_ok=True)
        tmp = self.settings_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            data = dict(self.extra_settings)
            data.update(self.settings)
            json.dump(data, f, indent=2)
        os.replace(tmp, self.settings_file())

    def send_settings(self):
        with self.lock:
            s = json.loads(json.dumps(self.settings))
        self.emit({"type": "settings", "settings": s, "storage": self.storage, "version": VERSION})

    def suggestions(self):
        home = os.path.expanduser("~")
        docs = os.path.join(home, "Documents")
        one_docs = os.path.join(home, "OneDrive", "Documents")
        if not os.path.isdir(docs) and os.path.isdir(one_docs):
            docs = one_docs
        out = {"default": os.path.join(docs, "3D Prints")}
        for label, cands in (("downloads", [os.path.join(home, "Downloads")]),
                             ("desktop", [os.path.join(home, "Desktop"), os.path.join(home, "OneDrive", "Desktop")])):
            for c in cands:
                if os.path.isdir(c):
                    out[label] = c
                    out[label + "_count"] = self.quick_count(c)
                    break
        out["default_exists"] = os.path.isdir(out["default"])
        return out

    def quick_count(self, folder, max_depth=2):
        n = 0
        base_depth = folder.rstrip("\\/").count(os.sep)
        for dirpath, dirnames, filenames in os.walk(folder):
            if dirpath.count(os.sep) - base_depth >= max_depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() not in SKIP_DIRS]
            for fn in filenames:
                if os.path.splitext(fn)[1].lower() in MODEL_EXTS:
                    n += 1
            if n > 5000:
                break
        return n

    # ---- jobs: main thread
    def job_hello(self):
        self.ensure_storage()
        self.load_settings()
        self.send_settings()
        self.emit({"type": "suggestions", "s": self.suggestions()})
        with self.lock:
            if self.scans_pending:
                # A scan is queued or running (the page was reloaded meanwhile): don't queue
                # another. If it's running, re-send what it found so far; the rest follows.
                if self.scan_running:
                    self.emit({"type": "scan_begin", "folders": list(self.settings["folders"])})
                    for i in range(0, len(self.scan_sent), 500):
                        self.emit({"type": "scan_files", "files": self.scan_sent[i:i + 500]})
                return
            files, truncated = self.files, self.truncated
            folders = list(self.settings["folders"])
        if files is not None:
            self.emit({"type": "scan_begin", "folders": folders})
            for i in range(0, len(files), 500):
                self.emit({"type": "scan_files", "files": files[i:i + 500]})
            self.emit({"type": "scan_done", "count": len(files), "truncated": truncated})
        elif folders:
            self.queue_scan()
        else:
            self.emit({"type": "scan_done", "count": 0, "truncated": False})

    def queue_scan(self):
        with self.lock:
            self.scans_pending += 1
        self.put("bulk", "scan")

    def job_add_folder(self, path, create):
        p = norm_path(path)
        if not p or not os.path.isabs(p):
            self.emit({"type": "notice", "level": "warn",
                       "text": "That doesn't look like a full folder path, for example D:\\3DPrints."})
            return
        if not os.path.isdir(p):
            if create:
                os.makedirs(p, exist_ok=True)
            else:
                self.emit({"type": "folder_missing", "path": p})
                return
        with self.lock:
            if any(same_path(p, f) for f in self.settings["folders"]):
                self.emit({"type": "notice", "level": "info", "text": "That folder is already in your library."})
                return
            self.settings["folders"].append(p)
            self.save_settings()
        self.send_settings()
        self.emit({"type": "notice", "level": "ok", "text": "Added %s. Looking for models now." % p})
        self.queue_scan()

    def job_remove_folder(self, path):
        with self.lock:
            self.settings["folders"] = [f for f in self.settings["folders"] if not same_path(f, path)]
            self.save_settings()
        self.send_settings()
        self.queue_scan()

    def job_toggle_fav(self, path):
        with self.lock:
            favs = self.settings["favorites"]
            if path in favs:
                favs.remove(path)
            else:
                favs.append(path)
            self.save_settings()
        self.send_settings()

    def job_set_option(self, key, value):
        with self.lock:
            if key == "printer_ip":
                v = str(value or "").strip()
                v = re.sub(r"^https?://", "", v, flags=re.I).rstrip("/")
                if v and not re.match(r"^[A-Za-z0-9.\-]+(:\d{1,5})?$", v):
                    self.emit({"type": "notice", "level": "warn",
                               "text": "The printer address should look like 192.168.0.50."})
                    return
                self.settings["printer_ip"] = v
                self.printer_base = None
            elif key == "moonraker_api_key":
                v = str(value or "").strip()
                if not API_KEY_RE.match(v):
                    self.emit({"type": "notice", "level": "warn",
                               "text": "That API key has spaces or unusual characters, so it wasn't saved. "
                                       "Copy it again exactly as Moonraker shows it."})
                    return
                self.settings["moonraker_api_key"] = v
                self.printer_base = None
            elif key == "stl_thumbs":
                self.settings["stl_thumbs"] = bool(value)
            elif key == "sort" and value in SORTS:
                self.settings["sort"] = value
            else:
                return
            self.save_settings()
        self.send_settings()

    def job_mesh(self, path, req, purpose, gen=None):
        gen = self.page_gen if gen is None else gen
        try:
            self._mesh(path, req, purpose, gen)
        finally:
            with self.lock:
                self.mesh_jobs.discard((gen, req))
                self.mesh_cancelled.discard((gen, req))

    def mesh_dropped(self, req, purpose, gen):
        """True if the page no longer wants this mesh: cancelled, superseded by a newer view,
        or asked for by a page that has since been reloaded (its req ids mean nothing now)."""
        with self.lock:
            return (gen != self.page_gen or (gen, req) in self.mesh_cancelled
                    or (purpose == "view" and req < self.view_req))

    def _mesh(self, path, req, purpose, gen):
        if self.mesh_dropped(req, purpose, gen):
            return
        if not self.allowed(path):
            self.emit({"type": "mesh_error", "req": req, "error": "That file isn't in your library folders."})
            return
        ext = os.path.splitext(path)[1].lower()
        size = os.path.getsize(path)
        if size > MAX_VIEW_BYTES:
            self.emit({"type": "mesh_error", "req": req,
                       "error": "This file is %d MB, which is too big for the preview." % (size // (1024 * 1024))})
            return
        note = ""
        if ext == ".stl":
            with open(path, "rb") as f:
                raw = f.read()
            raw, note = thin_stl(raw)
            kind = "stl"
        elif ext == ".3mf":
            arr, total, note = read_3mf(path)
            if not len(arr):
                self.emit({"type": "mesh_error", "req": req,
                           "error": "No model shapes were found in this 3MF."})
                return
            raw = arr.tobytes()
            del arr
            kind = "f32"
        else:
            self.emit({"type": "mesh_error", "req": req, "error": "Only STL and 3MF files have a 3D view."})
            return
        with self.lock:
            if self.mesh_dropped(req, purpose, gen):
                return
            # drain() sends mesh_begin, the chunks and mesh_done from here, a few per poll.
            self.readers[req] = {"purpose": purpose, "kind": kind, "note": note, "raw": raw,
                                 "n": max(1, -(-len(raw) // CHUNK)), "i": -1}

    def job_reveal(self, path):
        if not self.allowed(path):
            return
        if os.name == "nt":
            subprocess.Popen(["explorer.exe", "/select,", os.path.normpath(path)])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])

    def job_open_orca(self, path):
        if not self.allowed(path):
            return
        exe = None
        cands = []
        if "orca" in os.path.basename(sys.executable or "").lower():
            cands.append(sys.executable)
        for envname in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            base = os.environ.get(envname)
            if base:
                cands.append(os.path.join(base, "OrcaSlicer", "orca-slicer.exe"))
        for c in cands:
            if c and os.path.isfile(c):
                exe = c
                break
        if exe:
            subprocess.Popen([exe, os.path.normpath(path)])
            self.emit({"type": "notice", "level": "ok",
                       "text": ("Sent %s to Orca. If a second Orca window opened, turn on Preferences > General > "
                                "Allow only one OrcaSlicer instance.") % os.path.basename(path)})
        elif os.name == "nt":
            os.startfile(os.path.normpath(path))  # noqa: S606
            self.emit({"type": "notice", "level": "info",
                       "text": "Couldn't find orca-slicer.exe, so Windows opened the file with its default app."})

    # ---- jobs: bulk thread
    def allowed(self, path):
        with self.lock:
            if path in self.paths:
                return True
            folders = list(self.settings["folders"])
        return any(is_under(path, f) for f in folders)

    def job_scan(self):
        state = {"finished": False}
        try:
            self._scan(state)
        finally:
            with self.lock:
                if not state["finished"]:   # stopped early: _scan didn't get to finish_scan
                    self.finish_scan_locked()
                    # Same step as finish_scan_locked: the page stops "Looking for files…"
                    # and its auto-rescan works again.
                    self.emit({"type": "scan_done", "count": state.get("found", 0), "truncated": False})

    def finish_scan_locked(self):
        """Mark the scan as over. Called with the lock held, in the same step that sends
        scan_done, so a page reload (job_hello) never sees a finished scan as still running."""
        self.scans_pending = max(0, self.scans_pending - 1)
        self.scan_running = False
        self.scan_sent = []

    def send_scan_batch(self, batch):
        with self.lock:               # same lock as job_hello's re-send, so nothing is sent twice
            self.scan_sent.extend(batch)
            self.emit({"type": "scan_files", "files": batch})

    def _scan(self, state=None):
        state = state if state is not None else {}
        with self.lock:
            folders = list(self.settings["folders"])
            self.scan_running = True
            self.scan_sent = []
            self.emit({"type": "scan_begin", "folders": folders})
        files = []
        seen = set()
        batch = []
        truncated = False
        missing = False
        for root in folders:
            if not os.path.isdir(root):
                missing = True
                self.emit({"type": "notice", "level": "warn",
                           "text": "Can't open %s. Is the drive connected?" % root})
                continue
            for dirpath, entries in walk_files(root):
                rel = os.path.relpath(dirpath, root)
                rel = "" if rel == "." else rel
                for ent in entries:
                    fn = ent.name
                    kind = MODEL_EXTS.get(os.path.splitext(fn)[1].lower())
                    if not kind:
                        continue
                    full = os.path.join(dirpath, fn)
                    nk = os.path.normcase(full)
                    if nk in seen:
                        continue
                    try:
                        st = ent.stat()       # cached from the folder listing on Windows
                    except OSError:
                        continue
                    seen.add(nk)
                    e = {"p": full, "n": fn, "t": kind, "s": st.st_size, "m": int(st.st_mtime),
                         "r": root, "d": rel, "k": file_key(full, st)}
                    files.append(e)
                    state["found"] = len(files)
                    batch.append(e)
                    if len(batch) >= 400:
                        self.send_scan_batch(batch)
                        batch = []
                    if len(files) >= MAX_FILES:
                        truncated = True
                        break
                if truncated:
                    break
            if truncated:
                break
        if batch:
            self.send_scan_batch(batch)
        with self.lock:
            self.files = files
            self.truncated = truncated
            self.paths = set(e["p"] for e in files)
            self.finish_scan_locked()
            state["finished"] = True
            self.emit({"type": "scan_done", "count": len(files), "truncated": truncated})
        if not truncated and not missing:
            self.prune_thumbs(set(e["k"] for e in files))

    def prune_thumbs(self, keep):
        """After a full scan, delete cached thumbnails (in the plugin's own storage only)
        for files that are no longer in the library."""
        d = os.path.join(self.storage, "thumbs")
        if not os.path.isdir(d):
            return
        for fn in os.listdir(d):
            m = THUMB_FILE_RE.match(fn)
            if m and m.group(1) not in keep:
                try:
                    os.remove(os.path.join(d, fn))
                except OSError:
                    pass

    def thumbs_dir(self):
        d = os.path.join(self.storage, "thumbs")
        os.makedirs(d, exist_ok=True)
        return d

    def job_thumb(self, path, key):
        """Every page request gets exactly one 'thumb' reply, whatever happens."""
        reply = None
        try:
            reply = self._thumb(path, key)
        except Exception:  # noqa: BLE001  (unreadable / vanished / corrupt file: no thumbnail)
            reply = None
        finally:
            if reply is None:
                reply = {"type": "thumb", "k": key, "url": None, "info": None}
            with self.lock:
                n = self.thumb_queued.pop(key, 0)
            for _ in range(max(1, n)):
                self.emit(dict(reply))

    def _thumb(self, path, key):
        """Return the 'thumb' reply for one file, or None when there's no thumbnail."""
        if not KEY_RE.match(key or "") or not self.allowed(path):
            return None
        d = self.thumbs_dir()
        info = None
        info_file = os.path.join(d, key + ".json")
        if os.path.isfile(info_file):
            try:
                with open(info_file, "r", encoding="utf-8") as f:
                    info = json.load(f)
            except Exception:  # noqa: BLE001
                info = None
        for fmt in ("png", "jpg"):
            cf = os.path.join(d, key + "." + fmt)
            if os.path.isfile(cf):
                with open(cf, "rb") as f:
                    return {"type": "thumb", "k": key, "url": data_url(f.read(), fmt), "info": info}
        st = os.stat(path)            # raises if the file vanished: caught by job_thumb
        if getattr(st, "st_file_attributes", 0) & CLOUD_ATTRS:
            # OneDrive online-only file: reading it would download it. Not cached, since it
            # may be downloaded later.
            return {"type": "thumb", "k": key, "url": None, "info": info, "cloud": True}
        if os.path.isfile(os.path.join(d, key + ".none")):
            return {"type": "thumb", "k": key, "url": None, "info": info,
                    "render": path.lower().endswith((".stl", ".3mf"))}
        ext = os.path.splitext(path)[1].lower()
        raw, fmt = None, "png"
        if ext == ".3mf":
            try:
                raw, fmt = threemf_thumb(path)
            except Exception:  # noqa: BLE001
                raw = None
        elif MODEL_EXTS.get(ext) == "gcode":
            raw, fmt, info = gcode_extract(path)
            with open(info_file, "w", encoding="utf-8") as f:
                json.dump(info, f)
        if raw:
            with open(os.path.join(d, key + "." + fmt), "wb") as f:
                f.write(raw)
            return {"type": "thumb", "k": key, "url": data_url(raw, fmt), "info": info}
        render = ext in (".stl", ".3mf") and st.st_size <= MAX_THUMB_RENDER_BYTES
        if not render:
            open(os.path.join(d, key + ".none"), "w").close()
        return {"type": "thumb", "k": key, "url": None, "info": info, "render": render}

    def job_save_thumb(self, key, url):
        prefix = "data:image/png;base64,"
        if not KEY_RE.match(key or "") or not isinstance(url, str) or not url.startswith(prefix):
            return
        raw = base64.b64decode(url[len(prefix):])
        if len(raw) > 2 * 1024 * 1024:
            return
        with open(os.path.join(self.thumbs_dir(), key + ".png"), "wb") as f:
            f.write(raw)

    def job_save_dims(self, key, dims):
        """Store a model's size (from the page's 3D view) next to its cached thumbnail."""
        if not KEY_RE.match(key or "") or not isinstance(dims, list) or len(dims) != 3:
            return
        try:
            dims = [round(float(v), 1) for v in dims]
        except (TypeError, ValueError):
            return
        if not all(0 <= v <= 100000 for v in dims):   # also drops NaN
            return
        info_file = os.path.join(self.thumbs_dir(), key + ".json")
        info = {}
        if os.path.isfile(info_file):
            try:
                with open(info_file, "r", encoding="utf-8") as f:
                    info = json.load(f)
            except Exception:  # noqa: BLE001
                info = {}
            if not isinstance(info, dict):
                info = {}
        info["dims"] = dims
        tmp = info_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(info, f)
        os.replace(tmp, info_file)

    def job_clear_thumbs(self):
        d = self.thumbs_dir()
        n = 0
        for fn in os.listdir(d):
            if THUMB_FILE_RE.match(fn) or HTHUMB_FILE_RE.match(fn):
                os.remove(os.path.join(d, fn))
                n += 1
        self.emit({"type": "notice", "level": "ok", "text": "Cleared %d cached thumbnail files." % n})

    # ---- jobs: folder picker (own worker queue, it waits for you)
    def job_pick_folder(self):
        try:
            if os.name != "nt":
                self.emit({"type": "notice", "level": "warn", "text": "Browse only works on Windows."})
                return
            script = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "$f = New-Object System.Windows.Forms.FolderBrowserDialog;"
                "$f.Description = 'Pick the folder that holds your 3D model files';"
                "$f.ShowNewFolderButton = $true;"
                "$o = New-Object System.Windows.Forms.Form -Property @{TopMost = $true};"
                "if ($f.ShowDialog($o) -eq [System.Windows.Forms.DialogResult]::OK) { $f.SelectedPath }"
            )
            r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", script],
                               capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
            picked = (r.stdout or "").strip().splitlines()
            picked = picked[-1].strip() if picked else ""
            self.emit({"type": "picked", "path": picked})
        except Exception as e:  # noqa: BLE001
            self.emit({"type": "picked", "path": "", "error": str(e)})

    # ---- jobs: printer (Moonraker, available once ZMOD is installed)
    def api_headers(self, extra=None):
        h = {"Accept": "application/json"}
        key = self.settings.get("moonraker_api_key") or ""
        if key:
            h["X-Api-Key"] = key
        if extra:
            h.update(extra)
        return h

    @staticmethod
    def opener():
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def moonraker(self, path, timeout=3.0):
        """GET a Moonraker URL and return its JSON, trying the usual ports. Read-only requests only."""
        host = self.settings.get("printer_ip") or ""
        if not host:
            raise LookupError("no printer address set")
        bases = []
        if self.printer_base:
            bases.append(self.printer_base)
        if ":" in host:
            bases.append("http://%s" % host)
        else:
            bases += ["http://%s:7125" % host, "http://%s" % host]
        opener = self.opener()
        last = None
        auth = None
        for b in dict.fromkeys(bases):
            try:
                req = urllib.request.Request(b + path, headers=self.api_headers())
                with opener.open(req, timeout=timeout) as r:
                    data = json.loads(r.read().decode("utf-8", "replace"))
                self.printer_base = b
                return data
            except Exception as e:  # noqa: BLE001
                if isinstance(e, urllib.error.HTTPError):
                    e.close()         # an HTTPError holds the open response
                    if e.code in (401, 403):
                        auth = e      # the printer answered but wants a key: that's the useful error
                last = e
        self.printer_base = None
        raise auth or last

    def request_once(self, method, path, data=None, headers=None, timeout=10.0):
        """One request to the printer address that last answered (never retried, so a POST
        can't happen twice). Returns the raw response body."""
        base = self.printer_base
        if not base:
            raise LookupError("no printer address set")
        req = urllib.request.Request(base + path, data=data, method=method, headers=self.api_headers(headers))
        try:
            with self.opener().open(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            try:
                e.moonraker_message = self.http_error_message(e)
            finally:
                e.close()
            raise

    @staticmethod
    def http_error_message(e):
        try:
            body = json.loads(e.read(65536).decode("utf-8", "replace"))
            err = body.get("error")
            msg = err.get("message") if isinstance(err, dict) else err
            return str(msg) if msg else ""
        except Exception:  # noqa: BLE001
            return ""

    def printer_state(self):
        """Ask the printer what it's doing right now ('standby', 'printing', ...)."""
        data = self.moonraker("/printer/objects/query?print_stats=state", timeout=5.0)
        st = (data.get("result") or {}).get("status") or {}
        return (st.get("print_stats") or {}).get("state") or "unknown"

    @staticmethod
    def is_auth_error(e):
        return isinstance(e, urllib.error.HTTPError) and e.code in (401, 403)

    def friendly_net_error(self, e):
        if isinstance(e, LookupError):
            return "noip", "Add your printer's address in Settings to see this."
        if self.is_auth_error(e):
            return "offline", ("The printer asked for a password/API key. If you turned on a login for "
                               "Moonraker, paste its API key in Settings under Printer.")
        return "offline", ("Can't reach the printer. Check it's on and the address is right. "
                           "ZMOD must be installed for printer features.")

    def job_printer(self):
        try:
            q = ("/printer/objects/query?extruder=temperature,target&heater_bed=temperature,target"
                 "&print_stats=state,filename,print_duration,total_duration,message"
                 "&virtual_sdcard=progress&display_status=progress")
            data = self.moonraker(q)
            st = (data.get("result") or {}).get("status") or {}
            ex = st.get("extruder") or {}
            bed = st.get("heater_bed") or {}
            ps = st.get("print_stats") or {}
            prog = (st.get("display_status") or {}).get("progress")
            if not prog:
                prog = (st.get("virtual_sdcard") or {}).get("progress") or 0
            self.emit({"type": "printer", "ok": True, "ip": self.settings.get("printer_ip"),
                       "base": self.printer_base, "state": ps.get("state") or "unknown",
                       "file": ps.get("filename") or "", "duration": ps.get("print_duration") or 0,
                       "message": ps.get("message") or "", "progress": prog,
                       "nozzle": ex.get("temperature"), "nozzle_target": ex.get("target"),
                       "bed": bed.get("temperature"), "bed_target": bed.get("target"), "at": time.time()})
        except Exception as e:  # noqa: BLE001
            code, text = self.friendly_net_error(e)
            self.emit({"type": "printer", "ok": False, "code": code, "text": text, "detail": str(e),
                       "auth": self.is_auth_error(e)})
        finally:
            with self.lock:
                self.net_queued.discard("printer")

    @staticmethod
    def best_thumbnail(meta):
        """Relative path of the largest thumbnail in a history job's metadata, or ''."""
        best, area = "", -1
        thumbs = meta.get("thumbnails") if isinstance(meta, dict) else None
        for t in thumbs if isinstance(thumbs, list) else []:
            if not isinstance(t, dict) or not isinstance(t.get("relative_path"), str):
                continue
            try:
                a = int(t.get("width") or 0) * int(t.get("height") or 0)
            except (TypeError, ValueError):
                a = 0
            if a > area:
                best, area = t["relative_path"], a
        return best

    def job_history(self):
        try:
            data = self.moonraker("/server/history/list?limit=60&order=desc", timeout=5.0)
            host = self.settings.get("printer_ip") or ""
            jobs = []
            paths = {}
            for j in (data.get("result") or {}).get("jobs") or []:
                fn = j.get("filename") or ""
                meta = j.get("metadata") if isinstance(j.get("metadata"), dict) else {}
                hk = ""
                rel = self.best_thumbnail(meta)
                if fn and rel:
                    tpath = posixpath.normpath(posixpath.join(posixpath.dirname(fn), rel))
                    if not tpath.startswith(("../", "/")) and tpath != "..":
                        hk = hashlib.sha1(("%s|%s|%s" % (host, tpath, meta.get("modified") or ""))
                                          .encode("utf-8", "replace")).hexdigest()[:20]
                        paths[hk] = tpath
                jobs.append({"file": fn, "status": j.get("status") or "",
                             "start": j.get("start_time"), "end": j.get("end_time"),
                             "duration": j.get("print_duration") or j.get("total_duration") or 0,
                             "filament": j.get("filament_used") or 0,
                             "exists": j.get("exists") is True, "hk": hk})
            with self.lock:
                self.hthumb_paths = paths
            self.emit({"type": "history", "ok": True, "jobs": jobs})
            self.prune_printer_thumbs(set(paths))
        except Exception as e:  # noqa: BLE001
            code, text = self.friendly_net_error(e)
            self.emit({"type": "history", "ok": False, "code": code, "text": text, "detail": str(e),
                       "auth": self.is_auth_error(e)})
        finally:
            with self.lock:
                self.net_queued.discard("history")

    def prune_printer_thumbs(self, keep):
        """Delete cached printer thumbnails (plugin storage only) no longer in the history."""
        d = os.path.join(self.storage, "thumbs")
        if not os.path.isdir(d):
            return
        for fn in os.listdir(d):
            m = HTHUMB_FILE_RE.match(fn)
            if m and m.group(1) not in keep:
                try:
                    os.remove(os.path.join(d, fn))
                except OSError:
                    pass

    def job_printer_thumbs(self, keys):
        """Send the printer's own thumbnail for each history key, one 'hthumb' item each
        (from the cache when we have it). Every key asked for gets exactly one reply."""
        d = self.thumbs_dir()
        give_up = False
        for k in keys:
            url = None
            try:
                with self.lock:
                    tpath = self.hthumb_paths.get(k)
                if tpath and KEY_RE.match(k):
                    for fmt in ("png", "jpg"):
                        cf = os.path.join(d, "h_%s.%s" % (k, fmt))
                        if os.path.isfile(cf):
                            with open(cf, "rb") as f:
                                url = data_url(f.read(), fmt)
                            break
                    if url is None and not give_up:
                        url = self.fetch_printer_thumb(k, tpath, d)
            except urllib.error.HTTPError:
                url = None            # that one picture is missing: try the others
            except Exception:  # noqa: BLE001
                url = None
                give_up = True        # printer slow or gone: don't wait on each of the rest
            self.emit({"type": "hthumb", "k": k, "url": url})

    def fetch_printer_thumb(self, k, tpath, d):
        if not self.printer_base:
            self.printer_state()      # finds which address answers
        raw = self.request_once("GET", "/server/files/gcodes/" + urllib.parse.quote(tpath, safe="/"),
                                timeout=5.0)
        if len(raw) > MAX_PRINTER_THUMB:
            return None
        if raw.startswith(b"\x89PNG"):
            fmt = "png"
        elif raw.startswith(b"\xff\xd8"):
            fmt = "jpg"
        else:
            return None
        tmp = os.path.join(d, "h_%s.%s.tmp" % (k, fmt))
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, os.path.join(d, "h_%s.%s" % (k, fmt)))
        return data_url(raw, fmt)

    # ---- jobs: sending G-code to the printer and starting prints (net worker)
    def job_upload(self, path, then_print):
        """Copy a G-code file from the library to the printer. Only reads the file. Never
        starts a print: with then_print the page asks you to confirm first."""
        name = os.path.basename(path)
        reply = {"type": "upload_done", "ok": False, "path": path, "name": name, "print": bool(then_print)}
        try:
            if MODEL_EXTS.get(os.path.splitext(path)[1].lower()) != "gcode":
                reply["text"] = "Only G-code files can be sent to the printer. Slice the model in Orca first."
                return
            if not self.allowed(path) or not os.path.isfile(path):
                reply["text"] = "That file isn't in your library folders any more."
                return
            try:
                self.printer_state()  # finds the printer (and checks the API key) before sending
            except Exception as e:  # noqa: BLE001
                reply["text"] = self.friendly_net_error(e)[1]
                return
            size = os.path.getsize(path)
            boundary = "----orcalibrary" + hashlib.sha1(os.urandom(16)).hexdigest()
            safe = name.replace('"', "_").replace("\r", "_").replace("\n", "_")
            pre = ("--%s\r\nContent-Disposition: form-data; name=\"root\"\r\n\r\ngcodes\r\n"
                   "--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
                   "Content-Type: application/octet-stream\r\n\r\n" % (boundary, boundary, safe)).encode("utf-8")
            post = ("\r\n--%s--\r\n" % boundary).encode("ascii")
            progress = {"sent": 0, "at": 0.0}

            def body():
                # Exactly `size` bytes of the file, as Content-Length promised: a file that
                # grew is cut at `size`; one that shrank stops the upload instead of leaving
                # the printer waiting for bytes that never come.
                yield pre
                with open(path, "rb") as f:
                    while progress["sent"] < size:
                        part = f.read(min(UPLOAD_CHUNK, size - progress["sent"]))
                        if not part:
                            raise FileChangedError("the file got shorter while it was being sent")
                        progress["sent"] += len(part)
                        now = time.time()
                        if now - progress["at"] >= 0.5:
                            progress["at"] = now
                            self.emit({"type": "upload_progress", "path": path, "name": name,
                                       "sent": progress["sent"], "total": size})
                        yield part
                yield post

            self.emit({"type": "upload_progress", "path": path, "name": name, "sent": 0, "total": size})
            headers = {"Content-Type": "multipart/form-data; boundary=%s" % boundary,
                       "Content-Length": str(len(pre) + size + len(post))}
            try:
                raw = self.request_once("POST", "/server/files/upload", data=body(), headers=headers,
                                        timeout=60.0)
            except urllib.error.HTTPError as e:
                if self.is_auth_error(e):
                    reply["text"] = self.friendly_net_error(e)[1]
                else:
                    reply["text"] = "The printer didn't accept the file%s." % (
                        ": " + e.moonraker_message if getattr(e, "moonraker_message", "") else " (%s)" % e.code)
                return
            except FileChangedError:
                reply["text"] = "The file changed while it was being sent. Nothing was printed. Try again."
                return
            except Exception as e:  # noqa: BLE001
                if isinstance(getattr(e, "reason", None), FileChangedError):   # wrapped by urllib
                    reply["text"] = "The file changed while it was being sent. Nothing was printed. Try again."
                else:
                    reply["text"] = "Sending stopped part way: %s. Nothing was printed." % e
                return
            if progress["sent"] != size:
                reply["text"] = "The file changed while it was being sent. Try again."
                return
            remote = safe                # the name the printer was sent, if it doesn't say
            try:
                item = (json.loads(raw.decode("utf-8", "replace")).get("result") or {}).get("item") or {}
                if isinstance(item.get("path"), str) and item["path"]:
                    remote = item["path"]
            except Exception:  # noqa: BLE001
                pass
            reply.update({"ok": True, "remote": remote, "size": size})
        finally:
            with self.lock:
                self.uploading = False
            self.emit(reply)

    def job_start_print(self, filename):
        """Start printing a file that's already on the printer. Runs only after you confirmed
        in the page. Checks the printer is idle first, and never retries."""
        name = posixpath.basename(filename)
        try:
            try:
                state = self.printer_state()
            except Exception as e:  # noqa: BLE001
                self.emit({"type": "notice", "level": "warn",
                           "text": "Didn't start the print. " + self.friendly_net_error(e)[1]})
                return
            if state not in READY_STATES:
                what = {"printing": "printing something", "paused": "paused in the middle of a print"}.get(
                    state, "busy (%s)" % state)
                self.emit({"type": "notice", "level": "warn",
                           "text": "Didn't start %s: the printer is %s. Wait until it's finished." % (name, what)})
                return
            try:
                self.request_once("POST", "/printer/print/start?" + urllib.parse.urlencode({"filename": filename}),
                                  data=b"", timeout=10.0)
            except urllib.error.HTTPError as e:
                if self.is_auth_error(e):
                    text = self.friendly_net_error(e)[1]
                else:
                    text = getattr(e, "moonraker_message", "") or "error %s" % e.code
                self.emit({"type": "notice", "level": "warn",
                           "text": "The printer didn't start %s: %s" % (name, text)})
                return
            except Exception:  # noqa: BLE001
                self.emit({"type": "notice", "level": "warn",
                           "text": "The printer didn't answer in time, so it may or may not have started "
                                   "%s. Check the Printer page before trying again." % name})
                return
            self.emit({"type": "notice", "level": "ok", "text": "Printing %s." % name})
            self.emit({"type": "print_started", "filename": filename})
        finally:
            with self.lock:
                self.net_queued.discard("start_print")

    # ---- dispatch from the page (UI thread: keep it quick)
    def handle(self, data):
        t = data.get("type")
        if t == "hello":
            with self.lock:
                # A (re)loaded page starts its own mesh req ids: forget the old page's.
                self.page_gen += 1
                # Mesh replies still waiting to be sent belong to the old page: drop them.
                # (emit() takes this lock too, so nothing is added or lost meanwhile.)
                kept = [it for it in self.out if not str(it.get("type", "")).startswith("mesh_")]
                if len(kept) != len(self.out):
                    self.out.clear()
                    self.out.extend(kept)
                self.readers.clear()
                self.mesh_cancelled.clear()
                self.view_req = 0
            self.put("main", "hello")
        elif t == "rescan":
            self.queue_scan()
        elif t == "add_folder":
            self.put("main", "add_folder", str(data.get("path") or ""), bool(data.get("create")))
        elif t == "remove_folder":
            self.put("main", "remove_folder", str(data.get("path") or ""))
        elif t == "toggle_fav":
            self.put("main", "toggle_fav", str(data.get("path") or ""))
        elif t == "set_option":
            self.put("main", "set_option", str(data.get("key") or ""), data.get("value"))
        elif t == "thumb":
            k = str(data.get("k") or "")
            with self.lock:
                n = self.thumb_queued.get(k, 0)
                self.thumb_queued[k] = n + 1
                if n:
                    return            # already queued: that job replies once per request
            self.put("bulk", "thumb", str(data.get("path") or ""), k)
        elif t == "save_thumb":
            self.put("bulk", "save_thumb", str(data.get("k") or ""), data.get("url"))
        elif t == "save_dims":
            self.put("bulk", "save_dims", str(data.get("k") or ""), data.get("dims"))
        elif t == "clear_thumbs":
            self.put("bulk", "clear_thumbs")
        elif t == "mesh":
            try:
                req = int(data.get("req") or 0)
            except (TypeError, ValueError):
                return
            purpose = "thumb" if data.get("purpose") == "thumb" else "view"
            with self.lock:
                gen = self.page_gen
                if purpose == "view":
                    self.view_req = max(self.view_req, req)
                    for r in [r for r, rd in self.readers.items() if rd["purpose"] == "view" and r < req]:
                        del self.readers[r]   # an older view still being sent: no longer wanted
                self.mesh_jobs.add((gen, req))
            self.put("main" if purpose == "view" else "bulk", "mesh", str(data.get("path") or ""), req, purpose,
                     gen)
        elif t == "cancel_mesh":
            try:
                req = int(data.get("req") or 0)
            except (TypeError, ValueError):
                return
            with self.lock:
                key = (self.page_gen, req)
                if self.readers.pop(req, None) is None and key in self.mesh_jobs:
                    self.mesh_cancelled.add(key)   # still loading: the job drops it when done
        elif t == "pick_folder":
            self.put("dialog", "pick_folder")
        elif t == "reveal":
            self.put("main", "reveal", str(data.get("path") or ""))
        elif t == "open_orca":
            self.put("main", "open_orca", str(data.get("path") or ""))
        elif t in ("printer", "history"):
            with self.lock:
                if t in self.net_queued:
                    return
                self.net_queued.add(t)
            self.put("net", t)
        elif t == "printer_thumbs":
            keys = data.get("keys")
            keys = [str(k) for k in keys[:100]] if isinstance(keys, list) else []
            if keys:
                self.put("net", "printer_thumbs", keys)
        elif t == "upload":
            with self.lock:
                if self.uploading:
                    self.emit({"type": "notice", "level": "warn",
                               "text": "Already sending a file to the printer. Wait for it to finish."})
                    return
                self.uploading = True
            self.put("net", "upload", str(data.get("path") or ""), bool(data.get("print")))
        elif t == "start_print":
            fn = str(data.get("filename") or "")
            parts = fn.split("/")
            # Backslashes are refused, not rewritten: they'd name a different file on the printer.
            if (not fn or len(fn) > 1024 or fn.startswith("/") or ".." in parts or "\\" in fn
                    or MODEL_EXTS.get(posixpath.splitext(fn)[1].lower()) != "gcode"):
                self.emit({"type": "notice", "level": "warn", "text": "That doesn't look like a G-code file on the printer."})
                return
            with self.lock:
                if "start_print" in self.net_queued:
                    return
                self.net_queued.add("start_print")
            self.put("net", "start_print", fn)


ENGINE = Engine()


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<style>
:root { --bg: var(--orca-bg, #1f2126); --fg: var(--orca-fg, #e4e4e4); --muted: var(--orca-muted, #9a9ea6);
        --accent: var(--orca-accent, #009688); --accent-fg: var(--orca-accent-fg, #fff);
        --border: var(--orca-border, #3a3d44); --font: var(--orca-font, "Segoe UI", sans-serif); }
* { box-sizing: border-box; }
html, body { margin: 0; height: 100%; background: var(--bg); color: var(--fg); font-family: var(--font); font-size: 13px; }
#app { display: flex; flex-direction: column; height: 100%; }
header { display: flex; align-items: center; gap: 10px; padding: 8px 12px; border-bottom: 1px solid var(--border); flex-wrap: wrap; }
header .title { font-size: 16px; font-weight: 600; margin-right: 6px; }
nav { display: flex; gap: 2px; }
nav button { background: transparent; color: var(--fg); border: 0; padding: 6px 10px; border-radius: 4px; cursor: pointer; font-size: 13px; }
nav button.on { background: var(--accent); color: var(--accent-fg); }
nav button:hover:not(.on) { background: rgba(127,127,127,.15); }
.spacer { flex: 1; }
#pill { font-size: 12px; color: var(--muted); padding: 3px 8px; border: 1px solid var(--border); border-radius: 10px; cursor: pointer; white-space: nowrap; }
#pill.live { color: #4caf50; border-color: #4caf50; }
.toolbar { display: flex; gap: 8px; padding: 8px 12px; align-items: center; flex-wrap: wrap; }
input[type=text], input[type=password], select { background: rgba(127,127,127,.12); color: var(--fg); border: 1px solid var(--border); border-radius: 4px; padding: 6px 8px; font-size: 13px; font-family: inherit; }
input[type=text]:focus, input[type=password]:focus { outline: 1px solid var(--accent); }
#q { width: 260px; }
.chip { border: 1px solid var(--border); background: transparent; color: var(--fg); border-radius: 12px; padding: 3px 10px; cursor: pointer; font-size: 12px; }
.chip.on { background: var(--accent); border-color: var(--accent); color: var(--accent-fg); }
button.btn { background: var(--accent); color: var(--accent-fg); border: 0; padding: 6px 12px; border-radius: 4px; cursor: pointer; font-size: 13px; font-family: inherit; }
button.btn.ghost { background: transparent; color: var(--fg); border: 1px solid var(--border); }
button.btn:disabled { opacity: .5; cursor: default; }
main { flex: 1; overflow: auto; padding: 4px 12px 16px 12px; }
.count { color: var(--muted); font-size: 12px; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(168px, 1fr)); gap: 10px; }
.card { border: 1px solid var(--border); border-radius: 6px; overflow: hidden; cursor: pointer; position: relative; background: rgba(127,127,127,.05); }
.card:hover { border-color: var(--accent); }
.thumb { height: 140px; display: flex; align-items: center; justify-content: center; background: rgba(0,0,0,.18); }
.thumb img { max-width: 100%; max-height: 100%; object-fit: contain; }
.ext { font-size: 22px; font-weight: 700; color: var(--muted); letter-spacing: 1px; }
.meta { padding: 6px 8px; }
.name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-weight: 600; }
.sub { color: var(--muted); font-size: 11px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 2px; }
.star { position: absolute; top: 4px; right: 4px; background: rgba(0,0,0,.45); border: 0; color: #ddd; border-radius: 12px; width: 26px; height: 26px; cursor: pointer; font-size: 15px; line-height: 26px; padding: 0; }
.star.on { color: #ffc107; }
.badge { position: absolute; top: 6px; left: 6px; background: rgba(0,0,0,.5); color: #fff; font-size: 10px; padding: 1px 6px; border-radius: 8px; }
.empty { max-width: 640px; margin: 30px auto; line-height: 1.6; }
.empty h3 { margin: 0 0 8px 0; font-size: 16px; }
.panel { border: 1px solid var(--border); border-radius: 6px; padding: 12px 14px; margin: 10px 0; }
.panel h4 { margin: 0 0 8px 0; font-size: 14px; }
.row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 6px 0; }
.muted { color: var(--muted); }
.folder { display: flex; align-items: center; gap: 8px; padding: 6px 0; border-bottom: 1px solid var(--border); }
.folder:last-child { border-bottom: 0; }
.folder .path { flex: 1; word-break: break-all; }
table.hist { width: 100%; border-collapse: collapse; }
table.hist td, table.hist th { padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }
table.hist th { color: var(--muted); font-weight: 600; font-size: 12px; }
table.hist tr.link { cursor: pointer; }
table.hist tr.link:hover td { background: rgba(127,127,127,.08); }
.hthumb { width: 44px; height: 44px; display: flex; align-items: center; justify-content: center; background: rgba(0,0,0,.18); border-radius: 4px; overflow: hidden; }
.hthumb img { max-width: 100%; max-height: 100%; }
.st { padding: 2px 8px; border-radius: 8px; font-size: 11px; font-weight: 600; }
.st.completed { background: rgba(76,175,80,.2); color: #66bb6a; }
.st.cancelled, .st.klippy_shutdown { background: rgba(158,158,158,.2); color: #bdbdbd; }
.st.error, .st.klippy_disconnect, .st.server_exit { background: rgba(229,115,115,.2); color: #e57373; }
.st.in_progress, .st.printing { background: rgba(255,193,7,.2); color: #ffca28; }
.tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 10px; }
.tile { border: 1px solid var(--border); border-radius: 6px; padding: 12px; }
.tile .big { font-size: 26px; font-weight: 600; margin-top: 4px; }
.bar { height: 10px; background: rgba(127,127,127,.2); border-radius: 5px; overflow: hidden; margin-top: 8px; }
.bar div { height: 100%; background: var(--accent); }
#toast { position: fixed; bottom: 14px; left: 50%; transform: translateX(-50%); background: #333; color: #fff; padding: 8px 14px; border-radius: 6px; font-size: 13px; display: none; max-width: 80%; z-index: 50; box-shadow: 0 2px 10px rgba(0,0,0,.4); }
#fatal { display: none; background: #7f1d1d; color: #fff; padding: 10px 14px; font-size: 13px; line-height: 1.5; }
.cloud { position: absolute; bottom: 6px; right: 6px; background: rgba(0,0,0,.5); color: #fff; font-size: 10px; padding: 1px 6px; border-radius: 8px; }
.thumb { position: relative; }
#toast.warn { background: #8a5a00; } #toast.ok { background: #1b5e20; }
#overlay { position: fixed; inset: 0; background: rgba(0,0,0,.55); display: none; z-index: 20; }
#ov { position: absolute; inset: 24px; background: var(--bg); border: 1px solid var(--border); border-radius: 8px; display: flex; flex-direction: column; overflow: hidden; }
#ovhead { display: flex; align-items: center; gap: 8px; padding: 8px 12px; border-bottom: 1px solid var(--border); flex-wrap: wrap; }
#ovtitle { font-weight: 600; font-size: 14px; flex: 1; min-width: 200px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
#ovbody { flex: 1; position: relative; display: flex; min-height: 0; }
#gl { width: 100%; height: 100%; display: block; cursor: grab; }
#ovmsg { position: absolute; top: 50%; left: 50%; transform: translate(-50%,-50%); color: var(--muted); text-align: center; max-width: 70%; }
#ovinfo { position: absolute; left: 12px; bottom: 10px; color: var(--muted); font-size: 12px; pointer-events: none; }
#ovimg { margin: auto; max-width: 90%; max-height: 90%; }
.spin { display: inline-block; width: 14px; height: 14px; border: 2px solid var(--muted); border-top-color: transparent; border-radius: 50%; animation: sp 0.8s linear infinite; vertical-align: -2px; }
@keyframes sp { to { transform: rotate(360deg); } }
.dims { color: var(--muted); font-size: 11px; height: 14px; margin-top: 1px; white-space: nowrap; overflow: hidden; }
#upState { font-size: 12px; color: var(--muted); white-space: nowrap; }
#upState .bar { display: inline-block; width: 80px; height: 6px; margin: 0 0 1px 6px; vertical-align: middle; }
a.lnk { color: var(--accent); cursor: pointer; text-decoration: underline; font-size: 11px; }
table.hist td.act { white-space: nowrap; text-align: right; }
#confirm { position: fixed; inset: 0; background: rgba(0,0,0,.6); display: none; z-index: 40; align-items: center; justify-content: center; }
#confirm .box { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 18px 20px; max-width: 420px; width: calc(100% - 40px); box-shadow: 0 4px 24px rgba(0,0,0,.5); }
#confirm .box p { margin: 0 0 16px 0; line-height: 1.5; font-size: 14px; word-break: break-word; }
#confirm .box .row { justify-content: flex-end; margin: 0; }
</style></head>
<body>
<div id="app">
  <div id="fatal" role="alert"></div>
  <header>
    <span class="title">Library</span>
    <nav id="nav">
      <button data-v="all" class="on">All files</button>
      <button data-v="fav">Favorites</button>
      <button data-v="recent">Recently printed</button>
      <button data-v="printer">Printer</button>
      <button data-v="settings">Settings</button>
    </nav>
    <span class="spacer"></span>
    <span id="scanState" class="count"></span>
    <span id="upState"></span>
    <span id="pill" title="Printer status">Printer: not set</span>
  </header>
  <div class="toolbar" id="toolbar">
    <input type="text" id="q" placeholder="Search file names and folders  ( / )">
    <button class="chip on" data-f="all">All</button>
    <button class="chip" data-f="stl">STL</button>
    <button class="chip" data-f="3mf">3MF</button>
    <button class="chip" data-f="gcode">G-code</button>
    <select id="sort">
      <option value="newest">Newest first</option>
      <option value="name">Name</option>
      <option value="size">Biggest first</option>
      <option value="folder">Folder</option>
      <option value="printed">Last printed</option>
    </select>
    <span class="spacer"></span>
    <span class="count" id="count"></span>
    <button class="btn ghost" id="rescan" title="Look for new files">Refresh</button>
  </div>
  <main id="main"></main>
</div>
<div id="overlay"><div id="ov">
  <div id="ovhead">
    <span id="ovtitle"></span>
    <button class="btn ghost" id="ovstar">☆ Favorite</button>
    <button class="btn ghost" id="ovreveal">Show in folder</button>
    <button class="btn ghost" id="ovcopy">Copy path</button>
    <button class="btn" id="ovorca">Open in Orca</button>
    <button class="btn ghost" id="ovsend" style="display:none" title="Copy this G-code file to the printer without printing">Send to printer</button>
    <button class="btn" id="ovsendprint" style="display:none" title="Copy this G-code file to the printer, then ask before printing">Send &amp; print</button>
    <button class="btn ghost" id="ovclose">Close</button>
  </div>
  <div id="ovbody"><canvas id="gl"></canvas><img id="ovimg" style="display:none"><div id="ovmsg"></div><div id="ovinfo"></div></div>
</div></div>
<div id="toast"></div>
<div id="confirm" role="dialog" aria-modal="true"><div class="box">
  <p id="cfmsg"></p>
  <div class="row"><button class="btn ghost" id="cfno">Cancel</button><button class="btn" id="cfyes">Start print</button></div>
</div></div>

<script>
"use strict";
const BRIDGE = typeof window.orca !== 'undefined' && typeof orca.postMessage === 'function';
function send(m) { if (BRIDGE) orca.postMessage(m); }
function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function fmtSize(b) { if (b < 1024) return b + ' B'; if (b < 1048576) return (b/1024).toFixed(0) + ' KB'; if (b < 1073741824) return (b/1048576).toFixed(1) + ' MB'; return (b/1073741824).toFixed(2) + ' GB'; }
function fmtDate(s) { if (!s) return ''; const d = new Date(s * 1000); return d.toLocaleDateString(undefined, {year:'numeric', month:'short', day:'numeric'}); }
function fmtDateTime(s) { if (!s) return ''; const d = new Date(s * 1000); return d.toLocaleString(undefined, {month:'short', day:'numeric', hour:'numeric', minute:'2-digit'}); }
function fmtDur(sec) { sec = Math.round(sec || 0); const h = Math.floor(sec/3600), m = Math.floor((sec%3600)/60); return h ? `${h}h ${m}m` : `${m}m`; }
function baseName(p) { return String(p).split(/[\\/]/).pop(); }
function stem(n) { return n.replace(/\.[^.]+$/, '').toLowerCase(); }
// "Benchy_plate_1_PLA_1h23m.gcode" -> "benchy": drops extensions and the bits Orca adds
// (plate number, filament type, print time, layer height) so history names match model files.
const ORCA_TAIL = /[ _.-](?:plate[ _-]?\d+|\d+(?:\.\d+)?mm|(?=\d)(?:\d+d)?(?:\d+h)?(?:\d+m)?(?:\d+s)?|pla\+?|petg|pet|abs|asa|tpu|pa|pc|pva|hips|pla-cf|petg-cf|pa-cf|silk|matte)$/i;
function looseStem(name) {
  let n = baseName(name).toLowerCase();
  while (/\.(gcode|gco|g|3mf|stl)$/.test(n)) n = n.replace(/\.(gcode|gco|g|3mf|stl)$/, '');
  for (let i = 0; i < 8; i++) { const m = n.replace(ORCA_TAIL, ''); if (m === n || !m) break; n = m; }
  return n.replace(/[\s_.-]+/g, ' ').trim();
}
function dimsText(k) {
  const d = (S.info[k] || {}).dims;
  return d ? d.map(v => (+v).toFixed(v < 10 ? 1 : 0)).join(' × ') + ' mm' : '';
}

const S = {
  settings: {folders: [], favorites: [], printer_ip: '', moonraker_api_key: '', stl_thumbs: true, sort: 'newest'},
  storage: '', version: '', sugg: null,
  files: [], byKey: {}, scanning: false, scanned: false, truncated: false,
  pending: null, pendingByKey: null, lastScanAt: 0,
  view: 'all', filter: 'all', q: '', shown: 240,
  thumbs: {}, info: {}, thumbAsked: new Set(), thumbWait: [], thumbInFlight: 0,
  renderQueue: [], renderBusy: false,
  printer: null, history: null, lastPrinterAsk: 0, lastHistoryAsk: 0,
  hthumbs: {}, hthumbAsked: new Set(), upload: null, wasBusy: false, matchIdx: null, lpCache: null,
  // mesh req ids start from the clock, so they rarely repeat an earlier page's ids (Python also
  // counts pages), and stay below 2^31 in case Orca's bridge carries numbers as 32-bit ints
  meshes: {}, reqSeq: (Date.now() % 1000000000) + Math.floor(Math.random() * 1000000) + 1, current: null, missingFolder: null,
};
let favSet = new Set();

// ---------------- polling ----------------
let pollTimer = null;
function schedulePoll(ms) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(() => { send({type: 'poll'}); schedulePoll(3000); }, ms);
}
function localBusy() { return S.thumbInFlight > 0 || Object.keys(S.meshes).length > 0 || S.scanning; }

if (BRIDGE) {
  orca.onMessage(function (d) {
    if (!d || d.type !== 'batch') return;
    showFatal(d.error);
    for (const it of d.items || []) { try { handle(it); } catch (e) { console.error(e); } }
    schedulePoll((d.busy > 0 || localBusy()) ? 120 : 1200);
    pumpThumbs();
  });
}

function handle(it) {
  switch (it.type) {
    case 'settings':
      S.settings = it.settings; S.storage = it.storage; S.version = it.version;
      favSet = new Set(S.settings.favorites || []);
      document.getElementById('sort').value = S.settings.sort || 'newest';
      updatePill(); render(); break;
    case 'suggestions': S.sugg = it.s; render(); break;
    // A rescan fills a pending list and the old list stays on screen until scan_done.
    // The first scan (or one re-sent after a reload) fills the shown list as it goes.
    case 'scan_begin':
      S.scanning = true; S.pending = []; S.pendingByKey = {};
      if (!S.scanned) { S.files = S.pending; S.byKey = S.pendingByKey; S.truncated = false; }
      setScanState(); render(); break;
    case 'scan_files':
      if (!S.pending) { S.pending = []; S.pendingByKey = {}; }
      for (const f of it.files) { S.pending.push(f); S.pendingByKey[f.k] = f; }
      setScanState(); if (S.files === S.pending) renderSoon(); break;
    case 'scan_done':
      if (S.pending) { S.files = S.pending; S.byKey = S.pendingByKey; }
      S.pending = null; S.pendingByKey = null;
      S.scanning = false; S.scanned = true; S.truncated = !!it.truncated; S.lastScanAt = Date.now();
      setScanState(); render(); break;
    case 'thumb':
      S.thumbInFlight = Math.max(0, S.thumbInFlight - 1);
      if (it.info) { S.info[it.k] = it.info; updateDims(it.k); }
      if (it.url) setThumb(it.k, it.url);
      else if (it.cloud) { setThumbState(it.k, 'cloud'); }
      else if (it.render && S.settings.stl_thumbs) { S.renderQueue.push(it.k); pumpRender(); }
      else { S.thumbs[it.k] = 'none'; }
      break;
    case 'mesh_begin': case 'mesh_chunk': case 'mesh_done': case 'mesh_error': meshMsg(it); break;
    case 'printer': {
      S.printer = it; updatePill(); updateOvButtons();
      const busy = printerBusy();
      if (S.view === 'printer' || (S.view === 'recent' && busy !== S.wasBusy)) render();
      S.wasBusy = busy; break;
    }
    case 'history': {
      S.history = it;
      if (it.ok) {
        const keys = [...new Set(it.jobs.map(j => j.hk).filter(k => k && !S.hthumbs[k] && !S.hthumbAsked.has(k)))];
        if (keys.length) { keys.forEach(k => S.hthumbAsked.add(k)); send({type: 'printer_thumbs', keys}); schedulePoll(150); }
      }
      if (S.view === 'recent' || ((S.view === 'all' || S.view === 'fav') && S.settings.sort === 'printed')) render();
      break;
    }
    case 'hthumb':
      S.hthumbs[it.k] = it.url || 'none';
      if (it.url) document.querySelectorAll(`[data-hk="${it.k}"]`).forEach(el => { el.innerHTML = `<img src="${it.url}" alt="">`; });
      else if (S.view === 'recent') renderSoon();   // no printer picture: show the library one instead
      break;
    case 'upload_progress': S.upload = it; showUpload(); updateOvButtons(); break;
    case 'upload_done':
      S.upload = null; showUpload(); updateOvButtons();
      if (!it.ok) { toast(it.text || 'Sending to the printer failed.', 'warn'); break; }
      if (it.print) {
        // Never queue this one behind an open dialog: it could pop up under the pointer right
        // after a click on that dialog. Point at Print again instead.
        if (!askStart(it.remote, `${it.name} is on the printer.`))
          toast(`${it.name} is on the printer. To print it, use Print again in Recently printed.`, 'ok');
      }
      else toast(`Sent ${it.name} to the printer. Start it from the printer's screen or "Recently printed".`, 'ok');
      break;
    case 'print_started': askPrinter(true); break;
    case 'picked':
      if (it.error) toast('The folder picker could not open: ' + it.error, 'warn');
      else if (it.path) send({type: 'add_folder', path: it.path});
      break;
    case 'folder_missing': S.missingFolder = it.path; render(); break;
    case 'notice': toast(it.text, it.level); break;
    case 'error': errorToast(it); console.error(it); break;
  }
}

// Shown at the top of the page when the plugin can't run at all (e.g. no permission for threads).
function showFatal(text) {
  const el = document.getElementById('fatal');
  if (!el) return;
  if (text) { el.textContent = text; el.style.display = 'block'; }
  else if (el.style.display !== 'none') { el.style.display = 'none'; el.textContent = ''; }
}

// Error toasts: at most one per job type every few seconds; repeats are counted and summed up.
const errSeen = {};
function errorToast(it) {
  const job = it.job || 'work', now = Date.now();
  const e = errSeen[job] || (errSeen[job] = {last: 0, more: 0});
  if (now - e.last < 5000) { e.more++; return; }
  const extra = e.more ? ` (and ${e.more} more like it)` : '';
  e.last = now; e.more = 0;
  toast('Something went wrong (' + job + '): ' + it.error + extra, 'warn');
}

let toastTimer = null;
function toast(text, level) {
  const t = document.getElementById('toast');
  t.textContent = text; t.className = level || ''; t.style.display = 'block';
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.style.display = 'none', level === 'warn' ? 7000 : 3500);
}
function setScanState() {
  document.getElementById('scanState').innerHTML = S.scanning ? `<span class="spin"></span> Looking for files… ${(S.pending || S.files).length}` : '';
}
let renderTimer = null;
function renderSoon() { if (!renderTimer) renderTimer = setTimeout(() => { renderTimer = null; render(); }, 300); }

// ---------------- thumbnails ----------------
const io = ('IntersectionObserver' in window) ? new IntersectionObserver(entries => {
  for (const e of entries) if (e.isIntersecting) { askThumb(e.target.dataset.k); io.unobserve(e.target); }
}, {root: document.getElementById('main'), rootMargin: '300px'}) : null;

function askThumb(k) {
  if (!k || S.thumbs[k] || S.thumbAsked.has(k)) return;
  S.thumbAsked.add(k); S.thumbWait.push(k); pumpThumbs();
}
function pumpThumbs() {
  while (S.thumbInFlight < 12 && S.thumbWait.length) {
    const k = S.thumbWait.shift(); const f = S.byKey[k]; if (!f) continue;
    S.thumbInFlight++; send({type: 'thumb', path: f.p, k: k});
  }
  if (S.thumbInFlight) schedulePoll(120);
}
function thumbHtml(f) {
  const t = S.thumbs[f.k];
  if (t && t !== 'none' && t !== 'cloud') return `<img src="${t}" alt="">`;
  const ext = `<span class="ext">${f.t === 'gcode' ? 'G-CODE' : f.t.toUpperCase()}</span>`;
  return t === 'cloud' ? ext + '<span class="cloud" title="Online-only OneDrive file: no preview until it is downloaded">cloud</span>' : ext;
}
function setThumbState(k, state) {
  S.thumbs[k] = state;
  const f = S.byKey[k]; if (!f) return;
  document.querySelectorAll(`.thumb[data-k="${k}"]`).forEach(el => { el.innerHTML = thumbHtml(f); });
}
function setThumb(k, url) {
  S.thumbs[k] = url;
  document.querySelectorAll(`[data-k="${k}"]`).forEach(el => { el.innerHTML = `<img src="${url}" alt="">`; });
}

// ---------------- mesh transport ----------------
function requestMesh(path, purpose, cb) {
  if (S.reqSeq >= 2147483647) S.reqSeq = 1;   // wrap before 2^31 - 1 (never in practice)
  const req = S.reqSeq++;
  S.meshes[req] = {purpose, cb, parts: [], n: 0, kind: '', got: 0, note: ''};
  send({type: 'mesh', path, req, purpose});
  schedulePoll(60);
  return req;
}
// Stop a mesh request: Python drops what it hasn't sent yet, and late pieces are ignored.
function cancelMesh(req) {
  if (!req || !S.meshes[req]) return;
  delete S.meshes[req];
  send({type: 'cancel_mesh', req});
}
function b64ToBytes(b64) { const s = atob(b64); const u = new Uint8Array(s.length); for (let i = 0; i < s.length; i++) u[i] = s.charCodeAt(i); return u; }
function meshMsg(it) {
  const m = S.meshes[it.req]; if (!m) return;
  if (it.type === 'mesh_error') { delete S.meshes[it.req]; m.cb(null, it.error); return; }
  if (it.type === 'mesh_begin') { m.n = it.chunks; m.kind = it.kind; m.note = it.note || ''; m.bytes = it.bytes; m.parts = new Array(it.chunks); if (m.purpose === 'view') ovMsg(`<span class="spin"></span> Loading ${fmtSize(it.bytes)}…`); return; }
  if (it.type === 'mesh_chunk') { m.parts[it.i] = b64ToBytes(it.b64); m.got++; if (m.purpose === 'view' && m.n > 1) ovMsg(`<span class="spin"></span> Loading… ${Math.round(100*m.got/m.n)}%`); return; }
  if (it.type === 'mesh_done') {
    delete S.meshes[it.req];
    const all = new Uint8Array(m.bytes); let off = 0;
    for (const p of m.parts) { all.set(p, off); off += p.length; }
    let pos;
    try { pos = m.kind === 'stl' ? parseSTL(all) : new Float32Array(all.buffer, 0, Math.floor(all.length / 4)); }
    catch (e) { m.cb(null, 'Could not read this model: ' + e.message); return; }
    m.cb(pos, null, m.note);
  }
}
function parseSTL(u8) {
  // ASCII if it starts with "solid", says "facet" early on and the start is all printable.
  function looksAscii() {
    const n = Math.min(u8.length, 1024);
    for (let i = 0; i < n; i++) { const c = u8[i]; if ((c < 32 || c > 126) && c !== 9 && c !== 10 && c !== 13) return false; }
    const head = String.fromCharCode.apply(null, u8.subarray(0, n));
    return /^solid/i.test(head) && head.indexOf('facet') >= 0;
  }
  const dv = new DataView(u8.buffer, u8.byteOffset, u8.byteLength);
  if (u8.length >= 84) {
    const n = dv.getUint32(80, true);
    if (84 + n * 50 <= u8.length && !looksAscii()) {   // bytes after the last triangle are ignored
      const pos = new Float32Array(n * 9);
      for (let i = 0; i < n; i++) {
        const o = 84 + i * 50 + 12;
        for (let j = 0; j < 9; j++) pos[i * 9 + j] = dv.getFloat32(o + j * 4, true);
      }
      return pos;
    }
  }
  const text = new TextDecoder().decode(u8);
  const re = /vertex\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)/g;
  const out = []; let m;
  while ((m = re.exec(text))) out.push(+m[1], +m[2], +m[3]);
  if (!out.length) throw new Error('no triangles found');
  return new Float32Array(out.slice(0, out.length - out.length % 9));
}

// ---------------- WebGL viewer ----------------
function Viewer(canvas, opts) {
  opts = opts || {};
  const gl = canvas.getContext('webgl', {antialias: true, preserveDrawingBuffer: !!opts.keep}) ||
             canvas.getContext('experimental-webgl', {preserveDrawingBuffer: !!opts.keep});
  if (!gl) throw new Error('This view cannot draw 3D (no WebGL).');
  const vs = `attribute vec3 aP; attribute vec3 aN; uniform mat4 uV; uniform mat4 uP; varying vec3 vN;
    void main(){ vN = (uV * vec4(aN, 0.0)).xyz; gl_Position = uP * uV * vec4(aP, 1.0); }`;
  const fs = `precision mediump float; varying vec3 vN; uniform vec4 uC; uniform float uLit;
    void main(){ if (uLit < 0.5) { gl_FragColor = uC; return; }
      vec3 n = normalize(vN); float d = abs(dot(n, normalize(vec3(0.35, 0.55, 1.0))));
      float d2 = abs(dot(n, normalize(vec3(-0.6, -0.2, 0.4))));
      gl_FragColor = vec4(uC.rgb * (0.28 + 0.62 * d + 0.18 * d2), 1.0); }`;
  function sh(t, s) { const o = gl.createShader(t); gl.shaderSource(o, s); gl.compileShader(o); if (!gl.getShaderParameter(o, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(o)); return o; }
  const pr = gl.createProgram(); gl.attachShader(pr, sh(gl.VERTEX_SHADER, vs)); gl.attachShader(pr, sh(gl.FRAGMENT_SHADER, fs)); gl.linkProgram(pr);
  if (!gl.getProgramParameter(pr, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(pr));
  gl.useProgram(pr);
  const L = {P: gl.getAttribLocation(pr, 'aP'), N: gl.getAttribLocation(pr, 'aN'), V: gl.getUniformLocation(pr, 'uV'),
             Pr: gl.getUniformLocation(pr, 'uP'), C: gl.getUniformLocation(pr, 'uC'), Lit: gl.getUniformLocation(pr, 'uLit')};
  const pb = gl.createBuffer(), nb = gl.createBuffer(), gb = gl.createBuffer();
  let count = 0, gridCount = 0;
  const cam = {yaw: -Math.PI / 4 - 0.3, pitch: 0.55, dist: 100, tx: 0, ty: 0, tz: 0, r: 50, home: null};
  let dirty = true;
  const self = this;

  this.setMesh = function (pos) {
    const n = Math.floor(pos.length / 9) * 9; count = n / 3;
    let x0 = Infinity, y0 = Infinity, z0 = Infinity, x1 = -Infinity, y1 = -Infinity, z1 = -Infinity;
    const nor = new Float32Array(n);
    for (let i = 0; i < n; i += 9) {
      const ax = pos[i], ay = pos[i+1], az = pos[i+2], bx = pos[i+3], by = pos[i+4], bz = pos[i+5], cx = pos[i+6], cy = pos[i+7], cz = pos[i+8];
      const ux = bx-ax, uy = by-ay, uz = bz-az, vx = cx-ax, vy = cy-ay, vz = cz-az;
      let nx = uy*vz-uz*vy, ny = uz*vx-ux*vz, nz = ux*vy-uy*vx; const l = Math.hypot(nx, ny, nz) || 1; nx /= l; ny /= l; nz /= l;
      for (let j = 0; j < 9; j += 3) { nor[i+j] = nx; nor[i+j+1] = ny; nor[i+j+2] = nz;
        const x = pos[i+j], y = pos[i+j+1], z = pos[i+j+2];
        if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y; if (z < z0) z0 = z; if (z > z1) z1 = z; }
    }
    if (!isFinite(x0)) { x0 = y0 = z0 = -1; x1 = y1 = z1 = 1; }
    gl.bindBuffer(gl.ARRAY_BUFFER, pb); gl.bufferData(gl.ARRAY_BUFFER, n === pos.length ? pos : pos.subarray(0, n), gl.STATIC_DRAW);
    gl.bindBuffer(gl.ARRAY_BUFFER, nb); gl.bufferData(gl.ARRAY_BUFFER, nor, gl.STATIC_DRAW);
    const sx = x1-x0, sy = y1-y0, sz = z1-z0;
    cam.r = Math.max(0.5 * Math.hypot(sx, sy, sz), 0.001);
    cam.tx = (x0+x1)/2; cam.ty = (y0+y1)/2; cam.tz = (z0+z1)/2;
    cam.dist = cam.r / Math.sin(0.35) * 1.05;
    cam.home = {yaw: cam.yaw, pitch: cam.pitch, dist: cam.dist, tx: cam.tx, ty: cam.ty, tz: cam.tz};
    // floor grid at the model's lowest point, 10 mm squares
    const lines = []; const step = 10; const ext = Math.max(sx, sy) * 0.8 + 20;
    const gx0 = Math.floor((cam.tx - ext) / step) * step, gx1 = Math.ceil((cam.tx + ext) / step) * step;
    const gy0 = Math.floor((cam.ty - ext) / step) * step, gy1 = Math.ceil((cam.ty + ext) / step) * step;
    for (let x = gx0; x <= gx1 && lines.length < 60000; x += step) lines.push(x, gy0, z0, x, gy1, z0);
    for (let y = gy0; y <= gy1 && lines.length < 120000; y += step) lines.push(gx0, y, z0, gx1, y, z0);
    gridCount = lines.length / 3;
    gl.bindBuffer(gl.ARRAY_BUFFER, gb); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(lines), gl.STATIC_DRAW);
    self.size = [sx, sy, sz]; self.tris = count / 3;
    dirty = true; self.draw();
  };
  this.reset = function () { if (cam.home) Object.assign(cam, cam.home); dirty = true; };
  this.setAngle = function (yaw, pitch) { cam.yaw = yaw; cam.pitch = pitch; dirty = true; };

  function persp(fovy, asp, n, f) { const t = 1 / Math.tan(fovy / 2); return [t/asp,0,0,0, 0,t,0,0, 0,0,(f+n)/(n-f),-1, 0,0,2*f*n/(n-f),0]; }
  function lookAt(e, c, u) {
    let zx = e[0]-c[0], zy = e[1]-c[1], zz = e[2]-c[2]; let l = Math.hypot(zx, zy, zz) || 1; zx /= l; zy /= l; zz /= l;
    let xx = u[1]*zz-u[2]*zy, xy = u[2]*zx-u[0]*zz, xz = u[0]*zy-u[1]*zx; l = Math.hypot(xx, xy, xz) || 1; xx /= l; xy /= l; xz /= l;
    const yx = zy*xz-zz*xy, yy = zz*xx-zx*xz, yz = zx*xy-zy*xx;
    return [xx,yx,zx,0, xy,yy,zy,0, xz,yz,zz,0, -(xx*e[0]+xy*e[1]+xz*e[2]), -(yx*e[0]+yy*e[1]+yz*e[2]), -(zx*e[0]+zy*e[1]+zz*e[2]), 1];
  }
  function eye() { const cp = Math.cos(cam.pitch); return [cam.tx + cam.dist*cp*Math.cos(cam.yaw), cam.ty + cam.dist*cp*Math.sin(cam.yaw), cam.tz + cam.dist*Math.sin(cam.pitch)]; }

  this.draw = function () {
    const dpr = window.devicePixelRatio || 1;
    const w = opts.fixed ? canvas.width : Math.max(1, Math.round(canvas.clientWidth * dpr));
    const h = opts.fixed ? canvas.height : Math.max(1, Math.round(canvas.clientHeight * dpr));
    if (!opts.fixed && (canvas.width !== w || canvas.height !== h)) { canvas.width = w; canvas.height = h; }
    gl.viewport(0, 0, w, h);
    const bg = opts.bg || [0.13, 0.14, 0.16, 1];
    gl.clearColor(bg[0], bg[1], bg[2], bg[3]); gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT); gl.enable(gl.DEPTH_TEST);
    if (!count) return;
    const e = eye();
    const near = Math.max(cam.dist * 0.01, cam.r * 0.001), far = cam.dist + cam.r * 8 + 400;
    gl.uniformMatrix4fv(L.Pr, false, persp(0.7, w / h, near, far));
    gl.uniformMatrix4fv(L.V, false, lookAt(e, [cam.tx, cam.ty, cam.tz], [0, 0, 1]));
    if (!opts.noGrid && gridCount) {
      gl.uniform1f(L.Lit, 0); gl.uniform4f(L.C, 0.32, 0.34, 0.38, 1);
      gl.bindBuffer(gl.ARRAY_BUFFER, gb); gl.enableVertexAttribArray(L.P); gl.vertexAttribPointer(L.P, 3, gl.FLOAT, false, 0, 0);
      gl.disableVertexAttribArray(L.N); gl.vertexAttrib3f(L.N, 0, 0, 1);
      gl.drawArrays(gl.LINES, 0, gridCount);
    }
    gl.uniform1f(L.Lit, 1); gl.uniform4f(L.C, 0.20, 0.68, 0.62, 1);
    gl.bindBuffer(gl.ARRAY_BUFFER, pb); gl.enableVertexAttribArray(L.P); gl.vertexAttribPointer(L.P, 3, gl.FLOAT, false, 0, 0);
    gl.bindBuffer(gl.ARRAY_BUFFER, nb); gl.enableVertexAttribArray(L.N); gl.vertexAttribPointer(L.N, 3, gl.FLOAT, false, 0, 0);
    gl.drawArrays(gl.TRIANGLES, 0, count);
    dirty = false;
  };
  if (!opts.fixed) {
    let drag = null;
    canvas.addEventListener('mousedown', ev => { drag = {x: ev.clientX, y: ev.clientY, pan: ev.button === 2 || ev.button === 1 || ev.shiftKey}; canvas.style.cursor = 'grabbing'; ev.preventDefault(); });
    window.addEventListener('mouseup', () => { drag = null; canvas.style.cursor = 'grab'; });
    window.addEventListener('mousemove', ev => {
      if (!drag) return; const dx = ev.clientX - drag.x, dy = ev.clientY - drag.y; drag.x = ev.clientX; drag.y = ev.clientY;
      if (drag.pan) {
        const s = cam.dist * 0.0015; const cy = Math.cos(cam.yaw), sy = Math.sin(cam.yaw), sp = Math.sin(cam.pitch), cp = Math.cos(cam.pitch);
        const rx = -sy, ry = cy; const ux = -sp*cy, uy = -sp*sy, uz = cp;
        cam.tx += (-dx*rx + dy*ux) * s; cam.ty += (-dx*ry + dy*uy) * s; cam.tz += (dy*uz) * s;
      } else { cam.yaw -= dx * 0.008; cam.pitch = Math.max(-1.55, Math.min(1.55, cam.pitch + dy * 0.008)); }
      dirty = true;
    });
    canvas.addEventListener('contextmenu', ev => ev.preventDefault());
    canvas.addEventListener('wheel', ev => { cam.dist *= Math.exp(ev.deltaY * 0.0012); cam.dist = Math.max(cam.r * 0.05, Math.min(cam.r * 40, cam.dist)); dirty = true; ev.preventDefault(); }, {passive: false});
    canvas.addEventListener('dblclick', () => self.reset());
    (function loop() { if (canvas.clientWidth > 0 && (dirty || canvas.width !== Math.round(canvas.clientWidth * (window.devicePixelRatio || 1)))) self.draw(); requestAnimationFrame(loop); })();
  }
}

// thumbnail renderer for STL / 3MF without a built-in picture
let thumbViewer = null, thumbCanvas = null;
function pumpRender() {
  if (S.renderBusy || !S.renderQueue.length) return;
  const k = S.renderQueue.shift(); const f = S.byKey[k];
  if (!f || (S.thumbs[k] && S.thumbs[k] !== 'none')) { pumpRender(); return; }
  try {
    if (!thumbViewer) {
      thumbCanvas = document.createElement('canvas'); thumbCanvas.width = 256; thumbCanvas.height = 256;
      thumbViewer = new Viewer(thumbCanvas, {fixed: true, keep: true, noGrid: true, bg: [0.17, 0.18, 0.21, 1]});
    }
  } catch (e) { S.renderQueue = []; return; }
  S.renderBusy = true;
  let req = 0;
  const guard = setTimeout(() => { cancelMesh(req); S.thumbs[k] = 'none'; S.renderBusy = false; pumpRender(); }, 60000);
  req = requestMesh(f.p, 'thumb', (pos, err) => {
    clearTimeout(guard);
    if (pos && pos.length) {
      try {
        thumbViewer.setAngle(-Math.PI / 4 - 0.3, 0.5); thumbViewer.setMesh(pos); thumbViewer.draw();
        saveDims(k, thumbViewer.size);
        const url = thumbCanvas.toDataURL('image/png');
        setThumb(k, url); send({type: 'save_thumb', k, url});
      } catch (e) { S.thumbs[k] = 'none'; }
    } else { S.thumbs[k] = 'none'; }
    S.renderBusy = false; setTimeout(pumpRender, 30);
  });
}

// ---------------- the file viewer overlay ----------------
let viewer = null;
function ovMsg(html) { const m = document.getElementById('ovmsg'); m.innerHTML = html || ''; m.style.display = html ? 'block' : 'none'; }
function openFile(f) {
  cancelMesh(S.currentReq); S.currentReq = 0;
  S.current = f;
  document.getElementById('overlay').style.display = 'block';
  document.getElementById('ovtitle').textContent = f.n;
  document.getElementById('ovtitle').title = f.p;
  updateOvStar(); updateOvButtons();
  const canvas = document.getElementById('gl'), img = document.getElementById('ovimg'), info = document.getElementById('ovinfo');
  info.textContent = '';
  if (f.t === 'gcode') {
    canvas.style.display = 'none';
    const t = S.thumbs[f.k];
    const inf = S.info[f.k] || {};
    const bits = [];
    if (inf.time) bits.push('Print time ' + inf.time);
    if (inf.grams) bits.push(inf.grams + ' g');
    if (inf.filament) bits.push(inf.filament);
    if (inf.layer) bits.push(inf.layer + ' mm layers');
    bits.push(fmtSize(f.s), fmtDate(f.m));
    info.textContent = bits.join(' · ');
    if (t && t !== 'none' && t !== 'cloud') { img.src = t; img.style.display = 'block'; ovMsg(''); }
    else { img.style.display = 'none'; ovMsg('This G-code file has no preview picture. Sliced G-code has no 3D model to spin.'); }
    if (!S.info[f.k]) { askThumb(f.k); }
    return;
  }
  img.style.display = 'none'; canvas.style.display = 'block';
  try { if (!viewer) viewer = new Viewer(canvas); }
  catch (e) { ovMsg('This tab cannot draw 3D: ' + esc(e.message)); return; }
  viewer.setMesh(new Float32Array(0));
  ovMsg('<span class="spin"></span> Opening…');
  const req = requestMesh(f.p, 'view', (pos, err, note) => {
    if (S.current !== f || S.currentReq !== req) return;
    if (!pos) { ovMsg(esc(err || 'Could not open this model.')); return; }
    ovMsg('');
    viewer.setMesh(pos);
    saveDims(f.k, viewer.size);
    const sz = viewer.size.map(v => v.toFixed(1)).join(' × ');
    info.textContent = `${sz} mm · ${Math.round(viewer.tris).toLocaleString()} triangles · drag to turn, right-drag to move, scroll to zoom, double-click to reset` + (note ? ' · ' + note : '');
  });
  S.currentReq = req;
}
// Model size from the 3D view: shown on cards and kept with the thumbnail cache.
function saveDims(k, size) {
  if (!k || !size || size.length !== 3 || !size.every(v => isFinite(v) && v >= 0)) return;
  const dims = size.map(v => Math.round(v * 10) / 10);
  const old = (S.info[k] || {}).dims;
  if (old && old.every((v, i) => v === dims[i])) return;
  S.info[k] = Object.assign({}, S.info[k] || {}, {dims});
  updateDims(k); send({type: 'save_dims', k, dims});
}
function updateDims(k) { const t = dimsText(k); document.querySelectorAll(`[data-dk="${k}"]`).forEach(el => { el.textContent = t; }); }

// ---------------- sending to the printer ----------------
function printerBusy() { const p = S.printer; return !!(p && p.ok && (p.state === 'printing' || p.state === 'paused')); }
function updateOvButtons() {
  const f = S.current, a = document.getElementById('ovsend'), b = document.getElementById('ovsendprint');
  const show = !!(f && f.t === 'gcode' && S.settings.printer_ip);
  a.style.display = b.style.display = show ? '' : 'none';
  if (!show) return;
  const busy = printerBusy(), up = !!S.upload;
  a.disabled = b.disabled = busy || up;
  const why = busy ? 'The printer is busy printing.' : (up ? 'A file is being sent to the printer.' : '');
  a.title = why || 'Copy this G-code file to the printer without printing';
  b.title = why || 'Copy this G-code file to the printer, then ask before printing';
}
function sendToPrinter(f, thenPrint) {
  if (!f || S.upload) return;
  S.upload = {name: f.n, sent: 0, total: f.s}; showUpload(); updateOvButtons();
  send({type: 'upload', path: f.p, print: !!thenPrint}); schedulePoll(150);
}
function showUpload() {
  const el = document.getElementById('upState'), u = S.upload;
  if (!u) { el.innerHTML = ''; return; }
  const pct = u.total ? Math.min(100, Math.round(100 * u.sent / u.total)) : 0;
  el.innerHTML = `<span class="spin"></span> Sending ${esc(u.name)}… ${pct}%<span class="bar"><div style="width:${pct}%"></div></span>`;
}
// The only way a print starts: you press "Start print" in this dialog, then Python checks the printer is idle.
// A print dialog is never queued behind another one (it would pop up right where you just clicked):
// returns false if it couldn't be shown now.
function askStart(filename, intro) {
  if (!filename) return true;
  return showConfirm((intro ? intro + ' ' : '') + `Start printing ${baseName(filename)} now? Make sure the bed is clear.`, () => {
    send({type: 'start_print', filename}); toast('Asking the printer to start…'); schedulePoll(150);
  }, {noQueue: true});
}
let confirmOk = null;
const confirmQueue = [];   // non-print dialogs asked for while one is open: shown in turn, never swapped in
function showConfirm(text, onOk, opts) {
  if (confirmOpen()) {
    if (opts && opts.noQueue) return false;
    confirmQueue.push([text, onOk]); return true;
  }
  confirmOk = onOk;
  document.getElementById('cfmsg').textContent = text;
  document.getElementById('confirm').style.display = 'flex';
  document.getElementById('cfno').focus();
  return true;
}
function closeConfirm() {
  confirmOk = null; document.getElementById('confirm').style.display = 'none';
  const next = confirmQueue.shift();
  if (next) showConfirm(next[0], next[1]);
}
function confirmOpen() { return document.getElementById('confirm').style.display === 'flex'; }
document.getElementById('cfno').onclick = closeConfirm;
document.getElementById('cfyes').onclick = () => { const ok = confirmOk; closeConfirm(); if (ok) ok(); };
document.getElementById('confirm').addEventListener('mousedown', e => { if (e.target.id === 'confirm') closeConfirm(); });
document.getElementById('ovsend').onclick = () => sendToPrinter(S.current, false);
document.getElementById('ovsendprint').onclick = () => sendToPrinter(S.current, true);

function closeOverlay() { cancelMesh(S.currentReq); document.getElementById('overlay').style.display = 'none'; S.current = null; S.currentReq = 0; }
function updateOvStar() {
  const b = document.getElementById('ovstar'); if (!S.current) return;
  const on = favSet.has(S.current.p); b.textContent = on ? '★ Favorite' : '☆ Favorite';
}
document.getElementById('ovclose').onclick = closeOverlay;
document.getElementById('overlay').addEventListener('mousedown', e => { if (e.target.id === 'overlay') closeOverlay(); });
function overlayOpen() { return document.getElementById('overlay').style.display === 'block'; }
document.addEventListener('keydown', e => {
  const tag = (e.target && e.target.tagName) || '', typing = /^(INPUT|TEXTAREA|SELECT)$/.test(tag);
  if (e.key === 'Escape') {
    if (confirmOpen()) closeConfirm();
    else if (overlayOpen()) closeOverlay();
    else if (e.target.id === 'q' || (S.q && !typing)) { const q = document.getElementById('q'); q.value = ''; S.q = ''; q.blur(); S.shown = 240; render(); }
    else if (typing) e.target.blur();   // another field: just leave it, keep the search
    return;
  }
  if (confirmOpen() || overlayOpen()) return;
  const find = (e.key === 'f' || e.key === 'F') && (e.ctrlKey || e.metaKey) && !e.altKey;
  const slash = e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey;
  if ((find && (!typing || e.target.id === 'q')) || (slash && !typing)) {
    e.preventDefault();
    if (S.view !== 'all' && S.view !== 'fav') { S.view = 'all'; S.shown = 240; render(); }
    const q = document.getElementById('q'); q.focus(); q.select();
  }
});
document.getElementById('ovstar').onclick = () => { if (S.current) toggleFav(S.current.p); };
document.getElementById('ovreveal').onclick = () => { if (S.current) send({type: 'reveal', path: S.current.p}); };
document.getElementById('ovorca').onclick = () => { if (S.current) send({type: 'open_orca', path: S.current.p}); };
document.getElementById('ovcopy').onclick = () => { if (S.current) copyText(S.current.p); };
function copyText(t) {
  const ta = document.createElement('textarea'); ta.value = t; document.body.appendChild(ta); ta.select();
  let ok = false; try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
  document.body.removeChild(ta);
  if (!ok && navigator.clipboard) { navigator.clipboard.writeText(t).then(() => toast('Path copied.', 'ok'), () => toast(t)); return; }
  toast(ok ? 'Path copied.' : t, ok ? 'ok' : '');
}
function toggleFav(p) {
  if (favSet.has(p)) favSet.delete(p); else favSet.add(p);
  S.settings.favorites = Array.from(favSet);
  send({type: 'toggle_fav', path: p});
  updateOvStar(); render();
}

// ---------------- views ----------------
function visibleFiles() {
  let list = S.files;
  if (S.view === 'fav') list = list.filter(f => favSet.has(f.p));
  if (S.filter !== 'all') list = list.filter(f => f.t === S.filter);
  const words = S.q.toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length) list = list.filter(f => { const h = (f.n + ' ' + f.d).toLowerCase(); return words.every(w => h.includes(w)); });
  const sort = S.settings.sort || 'newest';
  list = list.slice();
  if (sort === 'newest') list.sort((a, b) => b.m - a.m);
  else if (sort === 'name') list.sort((a, b) => a.n.localeCompare(b.n, undefined, {numeric: true, sensitivity: 'base'}));
  else if (sort === 'size') list.sort((a, b) => b.s - a.s);
  else if (sort === 'folder') list.sort((a, b) => (a.d || '').localeCompare(b.d || '') || a.n.localeCompare(b.n));
  else if (sort === 'printed') {
    const lp = lastPrinted();
    if (!S.history && S.settings.printer_ip) askHistory(false);
    list.sort((a, b) => (lp[b.k] || 0) - (lp[a.k] || 0) || b.m - a.m);
  }
  return list;
}

function render() {
  document.querySelectorAll('#nav button').forEach(b => b.classList.toggle('on', b.dataset.v === S.view));
  const tb = document.getElementById('toolbar');
  tb.style.display = (S.view === 'all' || S.view === 'fav') && S.settings.folders.length ? 'flex' : 'none';
  const main = document.getElementById('main');
  if (!BRIDGE) { main.innerHTML = '<div class="empty"><h3>Open this inside OrcaSlicer</h3>This page talks to the Library plugin and only works in Orca\'s Library tab.</div>'; return; }
  if (S.view === 'settings') return renderSettings(main);
  if (S.view === 'recent') return renderRecent(main);
  if (S.view === 'printer') return renderPrinter(main);
  if (!S.settings.folders.length) return renderWelcome(main);
  const list = visibleFiles();
  const shown = list.slice(0, S.shown);
  document.getElementById('count').textContent = `${list.length.toLocaleString()} of ${S.files.length.toLocaleString()} files` + (S.truncated ? ' (stopped at 50,000)' : '');
  if (!list.length) {
    let msg = S.scanning ? '<span class="spin"></span> Looking for files…' :
      (S.view === 'fav' ? 'No favorites yet. Click the star on any file to add it here.' :
      (S.files.length ? 'Nothing matches that search.' : 'No STL, 3MF or G-code files were found in your library folders yet. Copy some in, then press Refresh.'));
    main.innerHTML = `<div class="empty">${msg}</div>`; return;
  }
  let html = '<div class="grid">';
  for (const f of shown) {
    const fav = favSet.has(f.p);
    html += `<div class="card" data-key="${f.k}">
      <div class="thumb" data-k="${f.k}">${thumbHtml(f)}</div>
      <span class="badge">${f.t === 'gcode' ? 'G-code' : f.t.toUpperCase()}</span>
      <button class="star ${fav ? 'on' : ''}" data-star="${f.k}" title="${fav ? 'Remove from favorites' : 'Add to favorites'}">${fav ? '★' : '☆'}</button>
      <div class="meta"><div class="name" title="${esc(f.p)}">${esc(f.n)}</div>
      <div class="sub">${esc(f.d || baseName(f.r))} · ${fmtSize(f.s)} · ${fmtDate(f.m)}</div>
      <div class="dims" data-dk="${f.k}">${dimsText(f.k)}</div></div></div>`;
  }
  html += '</div>';
  if (list.length > shown.length) html += `<div style="text-align:center;margin:14px"><button class="btn ghost" id="more">Show more (${(list.length - shown.length).toLocaleString()} left)</button></div>`;
  main.innerHTML = html;
  main.querySelectorAll('.thumb').forEach(el => { if (!S.thumbs[el.dataset.k]) { if (io) io.observe(el); else askThumb(el.dataset.k); } });
  const more = document.getElementById('more'); if (more) more.onclick = () => { S.shown += 240; render(); };
}

function renderWelcome(main) {
  const s = S.sugg || {};
  let quick = '';
  if (s.downloads) quick += `<div class="row"><button class="btn ghost" data-add="${esc(s.downloads)}">Add Downloads</button><span class="muted">${esc(s.downloads)}${s.downloads_count != null ? ' · about ' + s.downloads_count + ' model files' : ''}</span></div>`;
  if (s.desktop) quick += `<div class="row"><button class="btn ghost" data-add="${esc(s.desktop)}">Add Desktop</button><span class="muted">${esc(s.desktop)}${s.desktop_count != null ? ' · about ' + s.desktop_count + ' model files' : ''}</span></div>`;
  main.innerHTML = `<div class="empty">
    <h3>Where should your model files live?</h3>
    <p>The Library shows every STL, 3MF and G-code file under the folders you pick, including subfolders. You can add more folders, or a second drive, any time in Settings.</p>
    <div class="panel"><h4>Suggested: a new "3D Prints" folder</h4>
      <div class="row"><span class="muted">${esc(s.default || '')}</span></div>
      <div class="row"><button class="btn" id="useDefault" ${s.default ? '' : 'disabled'}>${s.default_exists ? 'Use this folder' : 'Create and use this folder'}</button></div>
      <div class="muted">Then move or save your models into it from File Explorer. The Library never moves files for you.</div>
    </div>
    <div class="panel"><h4>Or pick a folder you already use</h4>
      <div class="row"><button class="btn ghost" id="browse">Browse…</button><span class="muted">opens the Windows folder picker</span></div>
      ${quick}
      <div class="row"><input type="text" id="pathIn" placeholder="or paste a folder path, for example D:\\3DPrints" style="flex:1;min-width:260px"><button class="btn ghost" id="addPath">Add</button></div>
    </div>
    ${missingHtml()}
  </div>`;
  wireFolderButtons(main);
  const ud = document.getElementById('useDefault'); if (ud) ud.onclick = () => send({type: 'add_folder', path: s.default, create: true});
}
function missingHtml() {
  if (!S.missingFolder) return '';
  return `<div class="panel"><h4>That folder doesn't exist yet</h4><div class="row"><span class="muted">${esc(S.missingFolder)}</span></div>
    <div class="row"><button class="btn" id="createMissing">Create it</button><button class="btn ghost" id="cancelMissing">Cancel</button></div></div>`;
}
function wireFolderButtons(root) {
  const b = root.querySelector('#browse'); if (b) b.onclick = () => { send({type: 'pick_folder'}); toast('The folder picker is opening. It may appear behind Orca.'); };
  root.querySelectorAll('[data-add]').forEach(el => el.onclick = () => send({type: 'add_folder', path: el.dataset.add}));
  const ap = root.querySelector('#addPath'), pi = root.querySelector('#pathIn');
  if (ap && pi) { ap.onclick = () => { if (pi.value.trim()) send({type: 'add_folder', path: pi.value}); }; pi.onkeydown = e => { if (e.key === 'Enter') ap.onclick(); }; }
  const cm = root.querySelector('#createMissing'); if (cm) cm.onclick = () => { send({type: 'add_folder', path: S.missingFolder, create: true}); S.missingFolder = null; render(); };
  const cx = root.querySelector('#cancelMissing'); if (cx) cx.onclick = () => { S.missingFolder = null; render(); };
}

function renderSettings(main) {
  const s = S.settings;
  let folders = s.folders.map(f => `<div class="folder"><span class="path">${esc(f)}</span><button class="btn ghost" data-rm="${esc(f)}">Remove</button></div>`).join('') || '<div class="muted">No folders yet.</div>';
  main.innerHTML = `<div style="max-width:760px">
    <div class="panel"><h4>Library folders</h4>${folders}
      <div class="row" style="margin-top:10px"><button class="btn ghost" id="browse">Browse…</button>
      <input type="text" id="pathIn" placeholder="or paste a folder path" style="flex:1;min-width:240px"><button class="btn ghost" id="addPath">Add</button></div>
      ${missingHtml()}
    </div>
    <div class="panel"><h4>Printer</h4>
      <div class="muted">Your AD5X's address, the same one Orca uses. Recently printed and Printer status work once ZMOD is installed.</div>
      <div class="row"><input type="text" id="ip" value="${esc(s.printer_ip)}" placeholder="for example 192.168.0.50" style="width:220px">
      <button class="btn" id="saveIp">Save</button><button class="btn ghost" id="testIp">Test connection</button><span id="ipres" class="muted"></span></div>
      <div class="muted" style="margin-top:10px">Moonraker API key (optional). Only needed if you turned on a login for Moonraker; most ZMOD setups leave this empty.</div>
      <div class="row"><input type="password" id="apiKey" value="${esc(s.moonraker_api_key || '')}" placeholder="leave empty if not needed" style="width:300px" autocomplete="off">
      <button class="btn ghost" id="saveKey">Save key</button></div>
    </div>
    <div class="panel"><h4>Thumbnails</h4>
      <div class="row"><label><input type="checkbox" id="stlThumbs" ${s.stl_thumbs ? 'checked' : ''}> Draw thumbnails for STL files (and 3MF files without a picture)</label></div>
      <div class="row"><button class="btn ghost" id="clearThumbs">Clear thumbnail cache</button></div>
    </div>
    <div class="panel"><h4>About</h4>
      <div class="muted">Library ${esc(S.version)} · ${S.files.length.toLocaleString()} files · settings and thumbnails are kept in ${esc(S.storage)}</div>
    </div></div>`;
  wireFolderButtons(main);
  main.querySelectorAll('[data-rm]').forEach(el => el.onclick = () => send({type: 'remove_folder', path: el.dataset.rm}));
  document.getElementById('saveIp').onclick = () => { send({type: 'set_option', key: 'printer_ip', value: document.getElementById('ip').value}); toast('Saved.', 'ok'); setTimeout(() => askPrinter(true), 400); };
  document.getElementById('testIp').onclick = () => {
    send({type: 'set_option', key: 'printer_ip', value: document.getElementById('ip').value});
    document.getElementById('ipres').innerHTML = '<span class="spin"></span> Testing…';
    S.testingIp = true; setTimeout(() => askPrinter(true), 400);
  };
  document.getElementById('saveKey').onclick = () => { send({type: 'set_option', key: 'moonraker_api_key', value: document.getElementById('apiKey').value}); toast('Saved.', 'ok'); setTimeout(() => askPrinter(true), 400); };
  document.getElementById('stlThumbs').onchange = e => send({type: 'set_option', key: 'stl_thumbs', value: e.target.checked});
  document.getElementById('clearThumbs').onclick = () => { S.thumbs = {}; S.thumbAsked = new Set(); S.thumbWait = []; S.thumbInFlight = 0; S.renderQueue = []; send({type: 'clear_thumbs'}); };
}

// Lookup tables from file name to library file, rebuilt when the file list changes.
function matchIndex() {
  const m = S.matchIdx;
  if (m && m.files === S.files && m.len === S.files.length) return m;
  const rank = {gcode: 0, '3mf': 1, stl: 2};
  const better = (a, b) => !a || rank[b.t] < rank[a.t] || (rank[b.t] === rank[a.t] && b.m > a.m);
  const idx = {files: S.files, len: S.files.length, name: {}, stem: {}, loose: {}};
  for (const f of S.files) {
    const n = f.n.toLowerCase(), st = stem(n), ls = looseStem(n);
    if (!idx.name[n]) idx.name[n] = f;
    if (!idx.stem[st]) idx.stem[st] = f;
    if (ls && better(idx.loose[ls], f)) idx.loose[ls] = f;
  }
  return (S.matchIdx = idx);
}
// A printed file's match in the library: same name, then same name without extension,
// then the same model name once Orca's extras are dropped (G-code first, then 3MF, then STL).
function matchFile(name) {
  const idx = matchIndex(), b = baseName(name).toLowerCase();
  return idx.name[b] || idx.stem[stem(b)] || idx.loose[looseStem(b)] || null;
}
// file key -> when it was last printed (from the printer's history)
function lastPrinted() {
  const h = S.history, idx = matchIndex(), c = S.lpCache;
  if (c && c.h === h && c.idx === idx) return c.map;
  const map = {};
  if (h && h.ok) for (const j of h.jobs) {
    const f = matchFile(j.file), t = j.end || j.start || 0;
    if (f && t > (map[f.k] || 0)) map[f.k] = t;
  }
  S.lpCache = {h, idx, map};
  return map;
}
function renderRecent(main) {
  const h = S.history;
  if (!S.settings.printer_ip) { main.innerHTML = '<div class="empty"><h3>Recently printed</h3>Add your printer\'s address in Settings. This list comes from the printer itself once ZMOD is installed.</div>'; return; }
  if (!h) { main.innerHTML = '<div class="empty"><span class="spin"></span> Asking the printer…</div>'; askHistory(true); return; }
  if (!h.ok) { main.innerHTML = `<div class="empty"><h3>Recently printed</h3>${esc(h.text)}<div class="row" style="margin-top:10px"><button class="btn ghost" id="retry">Try again</button></div></div>`; document.getElementById('retry').onclick = () => { S.history = null; render(); }; return; }
  if (!h.jobs.length) { main.innerHTML = '<div class="empty">The printer has no print history yet.</div>'; return; }
  const busy = printerBusy();
  let html = '<table class="hist"><tr><th></th><th>File</th><th>Result</th><th>Finished</th><th>Print time</th><th>Filament</th><th></th></tr>';
  h.jobs.forEach((j, i) => {
    const f = matchFile(j.file); const lt = f && S.thumbs[f.k]; const ht = j.hk && S.hthumbs[j.hk];
    if (f && !lt) askThumb(f.k);
    let img = '';
    if (ht && ht !== 'none') img = `<img src="${ht}" alt="">`;
    else if (lt && lt !== 'none' && lt !== 'cloud') img = `<img src="${lt}" alt="">`;
    // The printer's own picture wins; until it arrives the library file's thumbnail stands in.
    const tattr = j.hk && !ht ? `data-hk="${j.hk}"` : (f && !img ? `data-k="${f.k}"` : '');
    const label = {completed: 'Completed', cancelled: 'Cancelled', error: 'Error', in_progress: 'Printing', printing: 'Printing', klippy_shutdown: 'Stopped', klippy_disconnect: 'Disconnected', server_exit: 'Interrupted'}[j.status] || j.status;
    const again = j.exists ? `<button class="btn ghost" data-again="${i}" ${busy ? 'disabled title="The printer is busy printing."' : 'title="Print this file again from the printer"'}>Print again</button>` : '';
    html += `<tr class="${f ? 'link' : ''}" data-j="${i}"><td><div class="hthumb" ${tattr}>${img}</div></td>
      <td>${esc(baseName(j.file))}${f ? `<div><a class="lnk" data-show="${i}" title="${esc(f.p)}">Show in library</a></div>` : '<div class="muted" style="font-size:11px">not in your library folders</div>'}</td>
      <td><span class="st ${esc(j.status)}">${esc(label)}</span></td><td>${fmtDateTime(j.end || j.start)}</td><td>${fmtDur(j.duration)}</td>
      <td>${j.filament ? (j.filament / 1000).toFixed(1) + ' m' : ''}</td><td class="act">${again}</td></tr>`;
  });
  main.innerHTML = html + '</table>';
  main.querySelectorAll('tr.link').forEach(tr => tr.onclick = () => { const f = matchFile(h.jobs[+tr.dataset.j].file); if (f) openFile(f); });
  main.querySelectorAll('[data-again]').forEach(b => b.onclick = e => {
    e.stopPropagation(); if (printerBusy()) return;
    askStart(h.jobs[+b.dataset.again].file);
  });
}

function renderPrinter(main) {
  const p = S.printer;
  if (!S.settings.printer_ip) { main.innerHTML = '<div class="empty"><h3>Printer status</h3>Add your printer\'s address in Settings. Status comes from the printer once ZMOD is installed.</div>'; return; }
  if (!p) { main.innerHTML = '<div class="empty"><span class="spin"></span> Asking the printer…</div>'; askPrinter(true); return; }
  if (!p.ok) { main.innerHTML = `<div class="empty"><h3>Printer status</h3>${esc(p.text)}</div>`; return; }
  const t = v => (v == null ? '–' : Math.round(v) + '°C');
  const state = {standby: 'Ready', printing: 'Printing', paused: 'Paused', complete: 'Finished', cancelled: 'Cancelled', error: 'Error'}[p.state] || p.state;
  const pct = Math.round((p.progress || 0) * 100);
  main.innerHTML = `<div class="tiles">
    <div class="tile"><div class="muted">State</div><div class="big">${esc(state)}</div>${p.message ? `<div class="muted">${esc(p.message)}</div>` : ''}</div>
    <div class="tile"><div class="muted">Nozzle</div><div class="big">${t(p.nozzle)}</div><div class="muted">target ${t(p.nozzle_target)}</div></div>
    <div class="tile"><div class="muted">Bed</div><div class="big">${t(p.bed)}</div><div class="muted">target ${t(p.bed_target)}</div></div>
    <div class="tile"><div class="muted">Progress</div><div class="big">${p.state === 'printing' || p.state === 'paused' ? pct + '%' : '–'}</div>
      <div class="bar"><div style="width:${pct}%"></div></div><div class="muted" style="margin-top:6px">${esc(baseName(p.file || ''))}${p.duration ? ' · ' + fmtDur(p.duration) + ' so far' : ''}</div></div>
  </div><div class="muted" style="margin-top:10px">Updates every few seconds while this page is open · ${esc(p.base || '')}</div>`;
}

function askPrinter(force) {
  if (!S.settings.printer_ip && !force) return;
  const now = Date.now(); if (!force && now - S.lastPrinterAsk < 4000) return;
  S.lastPrinterAsk = now; send({type: 'printer'}); schedulePoll(200);
}
function askHistory(force) {
  const now = Date.now(); if (!force && now - S.lastHistoryAsk < 30000) return;
  S.lastHistoryAsk = now; send({type: 'history'}); schedulePoll(200);
}
function updatePill() {
  const el = document.getElementById('pill'); const p = S.printer;
  el.classList.remove('live');
  if (!S.settings.printer_ip) { el.textContent = 'Printer: not set'; }
  else if (!p) { el.textContent = 'Printer: checking…'; }
  else if (!p.ok) { el.textContent = 'Printer: offline'; }
  else {
    el.classList.add('live');
    el.textContent = p.state === 'printing' ? `Printing ${Math.round((p.progress || 0) * 100)}% · ${Math.round(p.nozzle || 0)}°C` :
      `Printer: ${({standby: 'ready', complete: 'finished', paused: 'paused', cancelled: 'ready', error: 'error'}[p.state] || p.state)}`;
  }
  if (S.testingIp && p) {
    S.testingIp = false; const r = document.getElementById('ipres');
    if (r) r.textContent = p.ok ? 'Connected.' : 'No answer from the printer yet.';
  }
}
setInterval(() => {
  if (!S.settings.printer_ip) return;
  if (S.view === 'printer') askPrinter(false);
  else if (Date.now() - S.lastPrinterAsk > 20000) askPrinter(false);
  if (S.view === 'recent') askHistory(false);
}, 1000);

// ---------------- wiring ----------------
document.getElementById('nav').onclick = e => {
  const b = e.target.closest('button'); if (!b) return;
  S.view = b.dataset.v; S.shown = 240; S.missingFolder = null;
  if (S.view === 'recent') S.history = S.history && S.history.ok ? S.history : null;
  render();
};
document.getElementById('pill').onclick = () => { S.view = 'printer'; render(); };
document.getElementById('q').oninput = e => { S.q = e.target.value; S.shown = 240; renderSoon(); };
document.querySelectorAll('.chip').forEach(c => c.onclick = () => {
  S.filter = c.dataset.f; document.querySelectorAll('.chip').forEach(x => x.classList.toggle('on', x === c)); S.shown = 240; render();
});
document.getElementById('sort').onchange = e => { S.settings.sort = e.target.value; send({type: 'set_option', key: 'sort', value: e.target.value}); render(); };
document.getElementById('rescan').onclick = () => send({type: 'rescan'});
// Coming back to the tab after a while: look for new or changed files.
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible' || !BRIDGE) return;
  if (S.scanned && !S.scanning && (S.settings.folders || []).length && Date.now() - S.lastScanAt > 60000) {
    S.lastScanAt = Date.now(); send({type: 'rescan'}); schedulePoll(120);
  }
});
document.getElementById('main').addEventListener('click', e => {
  const star = e.target.closest('[data-star]');
  if (star) { e.stopPropagation(); const f = S.byKey[star.dataset.star]; if (f) toggleFav(f.p); return; }
  const card = e.target.closest('.card'); if (card) { const f = S.byKey[card.dataset.key]; if (f) openFile(f); }
});

render();
if (BRIDGE) { send({type: 'hello'}); schedulePoll(80); }
</script>
</body></html>
"""


class LibraryPage(orca.pages.PagesPluginCapabilityBase):
    def get_name(self):
        return "Library"

    def get_ui(self):
        return PAGE

    def on_load(self):
        try:
            ENGINE.ensure_storage()
        except Exception:  # noqa: BLE001
            pass

    def on_unload(self):
        ENGINE.stop.set()

    def on_message(self, data):
        if not isinstance(data, dict):
            return
        if data.get("type") == "poll":
            self.post_message(ENGINE.drain())
            return
        # If threads couldn't be started, only retry when the tab (re)loads, so a refused
        # permission doesn't prompt again on every click.
        if not ENGINE.start_error or data.get("type") == "hello":
            ENGINE.start()
        ENGINE.handle(data)


@orca.plugin
class LibraryPlugin(orca.base):
    def register_capabilities(self):
        orca.request_permissions(threading=True)
        orca.register_capability(LibraryPage)
