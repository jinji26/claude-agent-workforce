# /// script
# [tool.orcaslicer.plugin]
# name = "Library Tab Test"
# description = "A small check that a plugin tab can draw 3D. Adds a 'Library Test' tab with a spinning cube and a report you can copy."
# author = "James W (built with Claude)"
# version = "0.1.0"
# ///
"""Library Tab Test.

Adds one tab, "Library Test", next to Prepare / Preview / Device.
The page checks:
  * that the page <-> plugin message bridge works,
  * that WebGL (3D drawing) works in Orca's tab web view,
  * that a background worker thread can run and hand results back.
Everything it finds is shown in a report box with a Copy button.
"""

import json
import os
import platform
import queue
import sys
import threading
import time

import orca

_results = queue.Queue()
_worker_started = False


def _worker_job():
    """Runs on a background thread: a tiny piece of work, then report back."""
    t0 = time.time()
    total = 0
    for i in range(200000):
        total += i
    home = os.path.expanduser("~")
    try:
        names = os.listdir(home)
        listed = len(names)
        err = ""
    except Exception as e:  # noqa: BLE001
        listed = -1
        err = repr(e)
    _results.put({
        "type": "thread_result",
        "ok": True,
        "seconds": round(time.time() - t0, 3),
        "home_listed": listed,
        "home_error": err,
    })


PAGE = r"""
<!doctype html>
<html><head><meta charset="utf-8">
<style>
  body { font-family: var(--orca-font, sans-serif); background: var(--orca-bg, #1e1e1e);
         color: var(--orca-fg, #ddd); margin: 16px; }
  h2 { margin: 0 0 8px 0; }
  .muted { color: var(--orca-muted, #999); }
  .row { display: flex; gap: 16px; flex-wrap: wrap; align-items: flex-start; }
  canvas { border: 1px solid var(--orca-border, #444); border-radius: 6px; background: #20242a; }
  table { border-collapse: collapse; }
  td { padding: 3px 10px 3px 0; vertical-align: top; }
  .ok { color: #4caf50; font-weight: bold; }
  .bad { color: #e57373; font-weight: bold; }
  .wait { color: #e0b050; font-weight: bold; }
  textarea { width: 100%; height: 160px; font-family: monospace; font-size: 12px;
             background: rgba(0,0,0,.25); color: inherit; border: 1px solid var(--orca-border, #444); }
  button { background: var(--orca-accent, #009688); color: var(--orca-accent-fg, #fff);
           border: 0; padding: 7px 14px; border-radius: 4px; cursor: pointer; font-size: 13px; }
</style></head>
<body>
<h2>Library tab test</h2>
<div class="muted">If you can see a spinning, shaded cube below, Orca's tab can draw 3D and the full Library plugin will work inside Orca.</div>
<br>
<div class="row">
  <canvas id="c" width="320" height="320"></canvas>
  <table id="t"></table>
</div>
<br>
<div><b>Report</b> <span class="muted">(press Copy, then paste it to Claude)</span></div>
<textarea id="report" readonly></textarea><br><br>
<button id="copy">Copy report</button> <span id="copied" class="muted"></span>

<script>
const checks = {};
function setCheck(name, state, detail) {
  checks[name] = {state, detail: detail || ""};
  const t = document.getElementById('t');
  t.innerHTML = '';
  for (const [k, v] of Object.entries(checks)) {
    const cls = v.state === 'pass' ? 'ok' : (v.state === 'fail' ? 'bad' : 'wait');
    const label = v.state === 'pass' ? 'Works' : (v.state === 'fail' ? 'Failed' : 'Checking');
    t.insertAdjacentHTML('beforeend',
      `<tr><td>${k}</td><td class="${cls}">${label}</td><td class="muted">${String(v.detail).replace(/</g,'&lt;')}</td></tr>`);
  }
  writeReport();
}
let pyInfo = {};
function writeReport() {
  const lines = ['Library Tab Test 0.1.0 report', 'time: ' + new Date().toISOString(),
                 'userAgent: ' + navigator.userAgent];
  for (const [k, v] of Object.entries(checks)) lines.push(`${k}: ${v.state} ${v.detail}`);
  lines.push('python: ' + JSON.stringify(pyInfo));
  document.getElementById('report').value = lines.join('\n');
}

// ---- 1. Bridge
const hasBridge = typeof window.orca !== 'undefined' && typeof orca.postMessage === 'function';
setCheck('Message bridge', hasBridge ? 'wait' : 'fail', hasBridge ? 'sent hello' : 'window.orca missing');
setCheck('Background thread', 'wait', '');
if (hasBridge) {
  orca.onMessage(function (d) {
    if (!d) return;
    if (d.type === 'hello_reply') {
      pyInfo = d.info || {};
      setCheck('Message bridge', 'pass', 'round trip ' + (Date.now() - d.sent) + ' ms');
      writeReport();
    } else if (d.type === 'big_reply') {
      const mb = (d.b64 || '').length / 1048576;
      setCheck('Large message (8 MB)', mb > 7.9 ? 'pass' : 'fail', mb.toFixed(1) + ' MB in ' + (Date.now() - d.sent) + ' ms');
    } else if (d.type === 'poll_reply') {
      for (const r of (d.items || [])) {
        if (r.type === 'thread_result') {
          setCheck('Background thread', r.ok ? 'pass' : 'fail',
                   `${r.seconds}s, home folder entries: ${r.home_listed} ${r.home_error}`);
          clearInterval(pollTimer);
        }
      }
      if (d.thread_error) { setCheck('Background thread', 'fail', d.thread_error); clearInterval(pollTimer); }
    }
  });
  orca.postMessage({type: 'hello', sent: Date.now()});
  orca.postMessage({type: 'start_thread'});
  setCheck('Large message (8 MB)', 'wait', '');
  setTimeout(() => orca.postMessage({type: 'big', sent: Date.now()}), 1500);
}
const pollTimer = setInterval(() => { if (hasBridge) orca.postMessage({type: 'poll'}); }, 400);
setTimeout(() => {
  if (checks['Message bridge'].state === 'wait') setCheck('Message bridge', 'fail', 'no reply in 5 s');
  if (checks['Large message (8 MB)'] && checks['Large message (8 MB)'].state === 'wait') setCheck('Large message (8 MB)', 'fail', 'no reply in 15 s');
  if (checks['Background thread'].state === 'wait') setCheck('Background thread', 'fail', 'no result in 15 s');
}, 15000);

// ---- 2. Browser features the Library uses
setCheck('Base64 decode (atob)', typeof atob === 'function' ? 'pass' : 'fail', '');

// ---- 3. WebGL spinning cube
(function () {
  const canvas = document.getElementById('c');
  let gl = canvas.getContext('webgl2');
  let ver = 'WebGL 2';
  if (!gl) { gl = canvas.getContext('webgl') || canvas.getContext('experimental-webgl'); ver = 'WebGL 1'; }
  if (!gl) { setCheck('3D drawing (WebGL)', 'fail', 'no WebGL context'); return; }
  let renderer = '';
  try {
    const ext = gl.getExtension('WEBGL_debug_renderer_info');
    renderer = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
  } catch (e) { renderer = '?'; }

  const vs = `attribute vec3 p; attribute vec3 n; uniform mat4 m; uniform mat4 pr; varying float l;
    void main(){ vec3 nn = normalize((m*vec4(n,0.0)).xyz); l = 0.25 + 0.75*max(dot(nn, normalize(vec3(0.4,0.7,0.6))),0.0);
    gl_Position = pr*m*vec4(p,1.0); }`;
  const fs = `precision mediump float; varying float l; void main(){ gl_FragColor = vec4(vec3(0.0,0.59,0.53)*l + 0.05, 1.0); }`;
  function sh(type, src) { const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s)); return s; }
  let prog;
  try {
    prog = gl.createProgram(); gl.attachShader(prog, sh(gl.VERTEX_SHADER, vs)); gl.attachShader(prog, sh(gl.FRAGMENT_SHADER, fs));
    gl.linkProgram(prog); if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(prog));
  } catch (e) { setCheck('3D drawing (WebGL)', 'fail', 'shader: ' + e.message); return; }
  const P = [], N = [];
  const faces = [[[1,0,0],[0,1,0],[0,0,1]],[[-1,0,0],[0,0,1],[0,1,0]],[[0,1,0],[0,0,1],[1,0,0]],
                 [[0,-1,0],[1,0,0],[0,0,1]],[[0,0,1],[1,0,0],[0,1,0]],[[0,0,-1],[0,1,0],[1,0,0]]];
  for (const [n, u, v] of faces) {
    const c = (a, b) => [n[0]*.5 + u[0]*a*.5 + v[0]*b*.5, n[1]*.5 + u[1]*a*.5 + v[1]*b*.5, n[2]*.5 + u[2]*a*.5 + v[2]*b*.5];
    for (const q of [c(-1,-1), c(1,-1), c(1,1), c(-1,-1), c(1,1), c(-1,1)]) { P.push(...q); N.push(...n); }
  }
  function buf(data, attr) { const b = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, b);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data), gl.STATIC_DRAW);
    const loc = gl.getAttribLocation(prog, attr); gl.enableVertexAttribArray(loc); gl.vertexAttribPointer(loc, 3, gl.FLOAT, false, 0, 0); }
  gl.useProgram(prog); buf(P, 'p'); buf(N, 'n');
  gl.enable(gl.DEPTH_TEST);
  const f = 1 / Math.tan(0.4), near = 0.1, far = 20;
  const proj = [f,0,0,0, 0,f,0,0, 0,0,(far+near)/(near-far),-1, 0,0,2*far*near/(near-far),0];
  gl.uniformMatrix4fv(gl.getUniformLocation(prog, 'pr'), false, proj);
  const mloc = gl.getUniformLocation(prog, 'm');
  let frames = 0; const t0 = performance.now();
  function frame(t) {
    const a = t / 1000, b = t / 1600;
    const ca = Math.cos(a), sa = Math.sin(a), cb = Math.cos(b), sb = Math.sin(b);
    const m = [ca, sa*sb, -sa*cb, 0,  0, cb, sb, 0,  sa, -ca*sb, ca*cb, 0,  0, 0, -2.6, 1];
    gl.uniformMatrix4fv(mloc, false, m);
    gl.clearColor(0.13, 0.14, 0.16, 1); gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.drawArrays(gl.TRIANGLES, 0, P.length / 3);
    frames++;
    if (frames === 60) {
      const err = gl.getError();
      const fps = Math.round(60000 / (performance.now() - t0));
      setCheck('3D drawing (WebGL)', err === 0 ? 'pass' : 'fail', `${ver}, ${renderer}, about ${fps} fps` + (err ? ', GL error ' + err : ''));
    }
    requestAnimationFrame(frame);
  }
  setCheck('3D drawing (WebGL)', 'wait', ver + ', ' + renderer);
  requestAnimationFrame(frame);
})();

document.getElementById('copy').onclick = function () {
  const ta = document.getElementById('report');
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
  if (!ok && navigator.clipboard) { navigator.clipboard.writeText(ta.value).then(() => {}, () => {}); ok = true; }
  document.getElementById('copied').textContent = ok ? 'Copied.' : 'Select the text and press Ctrl+C.';
};
writeReport();
</script>
</body></html>
"""


class LibraryTestPage(orca.pages.PagesPluginCapabilityBase):
    def get_name(self):
        return "Library Test"

    def get_ui(self):
        return PAGE

    def on_message(self, data):
        global _worker_started
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        if kind == "hello":
            info = {
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "executable": sys.executable,
            }
            try:
                info["storage"] = str(orca.host.plugin.storage())
            except Exception as e:  # noqa: BLE001
                info["storage_error"] = repr(e)
            self.post_message({"type": "hello_reply", "sent": data.get("sent"), "info": info})
        elif kind == "start_thread":
            if not _worker_started:
                _worker_started = True
                try:
                    threading.Thread(target=_worker_job, name="library-test", daemon=True).start()
                except Exception as e:  # noqa: BLE001
                    self.post_message({"type": "poll_reply", "items": [], "thread_error": repr(e)})
        elif kind == "big":
            self.post_message({"type": "big_reply", "sent": data.get("sent"), "b64": "A" * (8 * 1024 * 1024)})
        elif kind == "poll":
            items = []
            while True:
                try:
                    items.append(_results.get_nowait())
                except queue.Empty:
                    break
            if items:
                self.post_message({"type": "poll_reply", "items": items})


@orca.plugin
class LibraryTestPlugin(orca.base):
    def register_capabilities(self):
        orca.request_permissions(threading=True)
        orca.register_capability(LibraryTestPage)
