"""A tiny fake Moonraker on 127.0.0.1 (random port) for tests.

mode: "ok" (default), "401" (every request is refused), "slow" (waits `delay` seconds first).
state: print_stats.state to report (default "printing").
jobs: history jobs to serve (default JOBS).
files: {"path/under/gcodes.png": bytes} served at /server/files/gcodes/<path> (URL-decoded).
Uploads and print starts are recorded in .uploads / .prints; every request's headers in .headers.
"""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

STATUS = {
    "extruder": {"temperature": 215.3, "target": 220.0},
    "heater_bed": {"temperature": 59.8, "target": 60.0},
    "print_stats": {"state": "printing", "filename": "benchy_PLA.gcode", "print_duration": 1234.5,
                    "total_duration": 1300.0, "message": ""},
    "virtual_sdcard": {"progress": 0.25},
    "display_status": {"progress": 0.42},
}

JOBS = [
    {"job_id": "000002", "filename": "benchy_PLA.gcode", "status": "completed", "start_time": 1700000000.0,
     "end_time": 1700003600.0, "print_duration": 3500.0, "total_duration": 3600.0, "filament_used": 1234.5,
     "metadata": {"thumbnails": [{"width": 32, "height": 32, "relative_path": ".thumbs/benchy_PLA-32x32.png"},
                                 {"width": 300, "height": 300,
                                  "relative_path": ".thumbs/benchy_PLA-300x300.png"}]}},
    {"job_id": "000001", "filename": "sub dir/vase.gcode", "status": "cancelled", "start_time": 1690000000.0,
     "end_time": 1690000600.0, "print_duration": 0, "total_duration": 600.0, "filament_used": 10.0,
     "metadata": {}},
]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep test output quiet
        pass

    def _gate(self):
        srv = self.server.fake
        srv.requests.append((self.command, self.path))
        srv.headers.append((self.command, self.path, dict(self.headers)))
        if srv.mode == "slow":
            time.sleep(srv.delay)
        if srv.mode == "401":
            self._json(401, {"error": {"code": 401, "message": "Unauthorized"}})
            return False
        return True

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if not self._gate():
            return
        u = urlparse(self.path)
        if u.path == "/printer/objects/query":
            want = parse_qs(u.query)
            full = dict(STATUS)
            if self.server.fake.state is not None:
                full["print_stats"] = dict(STATUS["print_stats"], state=self.server.fake.state)
            status = {k: full[k] for k in want if k in full}
            self._json(200, {"result": {"eventtime": 1.0, "status": status}})
        elif u.path == "/server/history/list":
            jobs = self.server.fake.jobs
            self._json(200, {"result": {"count": len(jobs), "jobs": jobs}})
        elif u.path.startswith("/server/files/gcodes/"):
            rel = unquote(u.path[len("/server/files/gcodes/"):])
            data = self.server.fake.files.get(rel)
            if data is None:
                self._json(404, {"error": {"code": 404, "message": "File not found"}})
                return
            try:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            self._json(404, {"error": {"code": 404, "message": "Not Found"}})

    def do_POST(self):
        if not self._gate():
            return
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        srv = self.server.fake
        if u.path == "/server/files/upload":
            srv.uploads.append({"headers": dict(self.headers), "body": body})
            m = re.search(rb'name="file"; filename="([^"]*)"', body)
            name = m.group(1).decode("utf-8", "replace") if m else "uploaded.gcode"
            reply = srv.upload_reply
            if reply is None:
                reply = {"result": {"item": {"path": name, "root": "gcodes"}, "action": "create_file"}}
            self._json(201, reply)
        elif u.path == "/printer/print/start":
            srv.prints.append({"query": parse_qs(u.query), "body": body})
            self._json(200, {"result": "ok"})
        else:
            self._json(404, {"error": {"code": 404, "message": "Not Found"}})


class FakeMoonraker:
    def __init__(self, mode="ok", delay=5.0, state=None, jobs=None, files=None):
        self.mode = mode
        self.delay = delay
        self.state = state
        self.jobs = JOBS if jobs is None else jobs
        self.files = dict(files or {})
        self.requests = []
        self.headers = []
        self.uploads = []
        self.prints = []
        self.upload_reply = None   # set to a dict to change what an upload answers
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.block_on_close = False
        self.httpd.fake = self
        self.port = self.httpd.server_address[1]
        self.address = "127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
