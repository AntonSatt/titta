#!/usr/bin/env python3
"""titta-live.py - live preview of the bench camera in the browser.

Opens a local page with the camera feed. The user zooms (up to 4x, in
software), pans and sets focus, then presses "Take photo". The crop they see
is saved at the camera's full resolution, from the sharpest frame of the last
half second, the path is printed to stdout and the script exits. With max
resolution ticked, the photo is retaken with titta.sh --max and cropped to
the same area.

Usage: titta-live.py [--question TEXT] [--camera NAME] [--timeout SECONDS]
                     [--no-browser]

Exit codes: 0 photo taken, 1 error, 2 cancelled, 3 timed out.
The page only listens on 127.0.0.1 and requires a random token. Focus always
starts on autofocus and manual focus set on the page is not saved.
"""

import argparse
import base64
import collections
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SKILL_DIR = Path(__file__).resolve().parent
TITTA = SKILL_DIR / "titta.sh"
IMAGE_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/titta-{os.getuid()}")) / "titta"
KEEP = 30  # same as titta.sh
MAX_ZOOM = 4

FOCUS = ["focus_automatic_continuous", "focus_auto", "focus_absolute"]
# The C920's own digital zoom only reaches about 1.2x at 1080p, so it is not
# used. It is still reset when the page starts and closes, in case something
# else left it on.
CAMERA_ZOOM = ["zoom_absolute", "pan_absolute", "tilt_absolute"]


def log(text):
    print(f"titta-live: {text}", file=sys.stderr, flush=True)


def v4l2(device, *args):
    return subprocess.run(["v4l2-ctl", "-d", device, *args],
                          capture_output=True, text=True)


def read_controls(device, names):
    """Read min, max, step and value for the controls in `names` that exist."""
    controls = {}
    for line in v4l2(device, "--list-ctrls").stdout.splitlines():
        m = re.match(r"\s*(\w+) 0x[0-9a-f]+ \((\w+)\)\s*:(.*)", line)
        if not m or m.group(1) not in names:
            continue
        fields = dict(re.findall(r"(\w+)=(-?\d+)", m.group(3)))
        controls[m.group(1)] = {
            "min": int(fields.get("min", 0)),
            "max": int(fields.get("max", 1)),
            "step": int(fields.get("step", 1)),
            "default": int(fields.get("default", 0)),
            "value": int(fields.get("value", 0)),
        }
    # Older kernels call the autofocus control focus_auto.
    if "focus_auto" in controls and "focus_automatic_continuous" not in controls:
        controls["focus_automatic_continuous"] = controls.pop("focus_auto")
    controls.pop("focus_auto", None)
    return controls


def set_control(device, name, value):
    ok = v4l2(device, "-c", f"{name}={value}").returncode == 0
    if not ok and name == "focus_automatic_continuous":
        ok = v4l2(device, "-c", f"focus_auto={value}").returncode == 0
    return ok


def preview_size(device):
    """1920x1080 MJPEG if the camera has it, otherwise its largest MJPEG size."""
    sizes, current = set(), None
    for line in v4l2(device, "--list-formats-ext").stdout.splitlines():
        m = re.search(r"\[\d+\]: '(\w+)'", line)
        if m:
            current = m.group(1)
        m = re.search(r"Size: Discrete (\d+)x(\d+)", line)
        if m and current == "MJPG":
            sizes.add((int(m.group(1)), int(m.group(2))))
    if (1920, 1080) in sizes:
        return 1920, 1080
    return max(sizes, key=lambda s: s[0] * s[1]) if sizes else None


def valid_crop(c):
    """A crop in relative coordinates {x, y, w, h}, or None for the full frame."""
    try:
        x, y, w, h = (float(c[k]) for k in ("x", "y", "w", "h"))
    except (KeyError, TypeError, ValueError):
        return None
    if not (0 <= x < 1 and 0 <= y < 1 and 1 / MAX_ZOOM - 1e-6 <= w <= 1 and 1 / MAX_ZOOM - 1e-6 <= h <= 1):
        return None
    if x + w > 1 + 1e-6 or y + h > 1 + 1e-6 or w > 0.999:
        return None  # full frame or broken, save without cropping
    return {"x": x, "y": y, "w": w, "h": h}


def new_path():
    IMAGE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    return IMAGE_DIR / f"titta-{stamp}.jpg"


def prune():
    for old in sorted(IMAGE_DIR.glob("titta-*.jpg"), key=lambda f: f.stat().st_mtime)[:-KEEP]:
        old.unlink(missing_ok=True)


def save(jpeg, crop, aspect):
    """Save JPEG bytes, cropped if there is a crop.

    The crop is relative to the preview frame with height/width `aspect`. A
    larger still mode may show the same width but a taller field (the C920's
    2304x1536 has 120 px extra above and below its 1080p field, measured), so
    the height is taken from a centred band with the preview's aspect. For a
    frame from the preview itself the band is the whole frame.
    """
    path = new_path()
    if crop is None:
        path.write_bytes(jpeg)
    else:
        c = crop
        band = f"(iw*{aspect})"
        vf = (f"crop=trunc(iw*{c['w']}/2)*2:trunc({band}*{c['h']}/2)*2:"
              f"trunc(iw*{c['x']}):trunc((ih-{band})/2+{band}*{c['y']})")
        result = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "jpeg_pipe", "-i", "pipe:0",
                                 "-vf", vf, "-q:v", "2", str(path)], input=jpeg, capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode(errors="replace").strip())
    prune()
    return path


class Camera:
    """ffmpeg reads the camera's own JPEG frames without re-encoding (UVC
    cameras like the C920 send complete JPEGs with Huffman tables) and the
    reader thread splits them up for the page."""

    def __init__(self, device, size):
        self.device = device
        self.size = size
        self.proc = None
        self.frame = None
        self.number = 0
        self.recent = collections.deque(maxlen=8)  # about half a second
        self.cond = threading.Condition()

    def start(self):
        width, height = self.size
        self.proc = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-f", "v4l2", "-input_format", "mjpeg", "-video_size", f"{width}x{height}",
             "-framerate", "15", "-i", self.device,
             "-c:v", "copy", "-f", "mjpeg", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._autofocus_after_start, daemon=True).start()

    def _read(self):
        buf = b""
        proc = self.proc
        while True:
            data = proc.stdout.read1(65536)
            if not data:
                break
            buf += data
            while True:
                start = buf.find(b"\xff\xd8")
                if start < 0:
                    buf = buf[-1:]
                    break
                end = buf.find(b"\xff\xd9", start + 2)
                if end < 0:
                    buf = buf[start:]
                    break
                with self.cond:
                    self.frame = buf[start:end + 2]
                    self.recent.append(self.frame)
                    self.number += 1
                    self.cond.notify_all()
                buf = buf[end + 2:]

    def _autofocus_after_start(self):
        # uvcvideo restores an old focus_absolute when the stream starts and the
        # C920 then turns autofocus off. Turn it on once frames are flowing.
        time.sleep(0.8)
        set_control(self.device, "focus_automatic_continuous", 1)

    def wait_for_new(self, after, timeout=2.0):
        with self.cond:
            self.cond.wait_for(lambda: self.number > after and self.frame is not None, timeout=timeout)
            return (self.frame, self.number) if self.number > after else (None, self.number)

    def sharpest(self):
        # The largest JPEG at the same quality has the most detail, so the least motion blur.
        with self.cond:
            return max(self.recent, key=len) if self.recent else None

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def error(self):
        if self.proc and self.proc.poll() not in (None, 0):
            return self.proc.stderr.read().decode(errors="replace").strip()
        return ""


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Titta</title>
<style>
  :root { --bg: #111418; --panel: #1b2027; --text: #e6e9ee; --dim: #9aa3ae;
          --accent: #4fb3ff; --ok: #3ccf7a; --line: #2c333d; }
  @media (prefers-color-scheme: light) {
    :root { --bg: #f4f5f7; --panel: #ffffff; --text: #1a1d21; --dim: #5d6670;
            --accent: #0a6fd6; --ok: #138a4a; --line: #dde1e6; }
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 15px/1.4 system-ui, sans-serif; }
  /* Everything fits on screen: the feed on the left, the controls in a column on the right. */
  main { height: 100vh; height: 100dvh; padding: 16px; display: grid; gap: 16px;
         grid-template-columns: minmax(0, 1fr) 300px; grid-template-rows: minmax(0, 1fr); }
  .feed { position: relative; background: #000; border-radius: 10px; overflow: hidden; min-height: 0; }
  #canvas { width: 100%; height: 100%; display: block; cursor: grab; touch-action: none; }
  #canvas.dragging { cursor: grabbing; }
  #zoombadge { position: absolute; top: 10px; left: 10px; background: rgba(0,0,0,.6);
               color: #fff; border-radius: 6px; padding: 2px 8px; font-size: 13px;
               font-variant-numeric: tabular-nums; pointer-events: none; }
  aside { display: flex; flex-direction: column; gap: 12px; min-height: 0; overflow-y: auto; }
  h1 { font-size: 18px; margin: 0; }
  #question { color: var(--dim); margin: 2px 0 0; }
  #question:empty { display: none; }
  .take-area { display: flex; flex-direction: column; gap: 6px; }
  .panel { display: flex; flex-direction: column; gap: 12px; background: var(--panel);
           border: 1px solid var(--line); border-radius: 10px; padding: 14px; }
  label { display: block; color: var(--dim); font-size: 13px; }
  label span { color: var(--text); float: right; font-variant-numeric: tabular-nums; }
  label.check { display: flex; gap: 6px; align-items: center; color: var(--text); font-size: 14px; }
  input[type=range] { width: 100%; accent-color: var(--accent); }
  input[type=range]:disabled { opacity: .4; }
  .row { display: flex; gap: 8px; }
  .row button { flex: 1; }
  button { font: inherit; border-radius: 8px; border: 1px solid var(--line);
           background: var(--panel); color: var(--text); padding: 10px 12px; cursor: pointer; }
  button.take { background: var(--accent); border-color: var(--accent); color: #fff;
                font-weight: 600; font-size: 17px; padding: 14px; width: 100%; }
  button:disabled { opacity: .5; cursor: default; }
  #status { color: var(--dim); min-height: 1.4em; }
  .tips { color: var(--dim); font-size: 13px; margin: 0; }
  kbd { border: 1px solid var(--line); border-radius: 4px; padding: 0 5px; font-size: 12px; }
  .done #status { color: var(--ok); font-weight: 600; }
  /* Narrow screens: everything stacked, Take photo pinned to the bottom. */
  @media (max-width: 820px) {
    main { height: auto; grid-template-columns: 1fr; grid-template-rows: auto; padding-bottom: 110px; }
    .feed { aspect-ratio: 16 / 9; }
    aside { overflow: visible; }
    .take-area { position: fixed; left: 0; right: 0; bottom: 0; z-index: 1; padding: 12px 16px;
                 background: var(--bg); border-top: 1px solid var(--line); }
  }
</style>
</head>
<body>
<main>
  <div class="feed"><canvas id="canvas"></canvas><div id="zoombadge">1.0x</div></div>
  <aside>
    <div>
      <h1>Bench camera</h1>
      <p id="question"></p>
    </div>
    <div class="take-area">
      <button class="take" id="take">Take photo</button>
      <div id="status"></div>
    </div>
    <div class="panel">
      <div>
        <label for="zoom">Zoom <span id="zoomvalue">1.0x</span></label>
        <input type="range" id="zoom" min="1" max="__MAX_ZOOM__" step="0.1" value="1">
      </div>
      <label class="check" id="afrow" hidden><input type="checkbox" id="autofocus" checked> Autofocus</label>
      <div id="focusrow" hidden>
        <label for="focus">Manual focus <span id="focusvalue"></span></label>
        <input type="range" id="focus" disabled>
      </div>
    </div>
    <label class="check"><input type="checkbox" id="max"> Max resolution (retaken after about 7 s, keep still)</label>
    <div class="row">
      <button id="reset">Full frame</button>
      <button id="cancel">Cancel</button>
    </div>
    <p class="tips">Scroll on the image to zoom towards the pointer, drag to pan,
      double-click to zoom in. <kbd>Space</kbd> take photo, <kbd>+</kbd>/<kbd>-</kbd>
      zoom, arrow keys pan, <kbd>0</kbd> full frame, <kbd>F</kbd> autofocus.</p>
  </aside>
</main>
<script>
const TOKEN = __TOKEN__;
const QUESTION = __QUESTION__;
const MAX_ZOOM = __MAX_ZOOM__;
const canvas = document.getElementById("canvas");
const ctx = canvas.getContext("2d");
const zoomSlider = document.getElementById("zoom");
let frame = null, lastNumber = 0, done = false;
let zoom = 1, cx = 0.5, cy = 0.5;   // centre of the crop, relative to the full frame
let view = null;                     // where the frame is drawn on the canvas, for the mouse

document.getElementById("question").textContent = QUESTION ? "Claude wants to see: " + QUESTION : "";
const status = t => document.getElementById("status").textContent = t;

async function post(path, data) {
  const res = await fetch(path, { method: "POST",
    headers: { "Content-Type": "application/json", "X-Token": TOKEN },
    body: JSON.stringify(data || {}) });
  return res.json();
}

function crop() {
  const w = 1 / zoom, h = 1 / zoom;
  const x = Math.min(Math.max(cx - w / 2, 0), 1 - w);
  const y = Math.min(Math.max(cy - h / 2, 0), 1 - h);
  return { x, y, w, h };
}

let sendTimer = null;
function changed() {
  const c = crop();
  cx = c.x + c.w / 2; cy = c.y + c.h / 2;   // clamp so the centre does not drift off
  zoomSlider.value = zoom;
  const text = zoom.toFixed(1) + "x";
  document.getElementById("zoomvalue").textContent = text;
  document.getElementById("zoombadge").textContent = text;
  draw();
  clearTimeout(sendTimer);
  sendTimer = setTimeout(() => post("/crop", c), 200);
}

function draw() {
  const dpr = window.devicePixelRatio || 1;
  const W = Math.round(canvas.clientWidth * dpr), H = Math.round(canvas.clientHeight * dpr);
  if (canvas.width !== W || canvas.height !== H) { canvas.width = W; canvas.height = H; }
  ctx.fillStyle = "#000";
  ctx.fillRect(0, 0, W, H);
  if (!frame) return;
  const c = crop();
  const sx = frame.width * c.x, sy = frame.height * c.y, sw = frame.width * c.w, sh = frame.height * c.h;
  const scale = Math.min(W / sw, H / sh);
  const dw = sw * scale, dh = sh * scale, dx = (W - dw) / 2, dy = (H - dh) / 2;
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(frame, sx, sy, sw, sh, dx, dy, dw, dh);
  view = { dx: dx / dpr, dy: dy / dpr, dw: dw / dpr, dh: dh / dpr };
}

// Zoom so that the point under the pointer (px, py in CSS pixels on the canvas) stays put.
function zoomTowards(newZoom, px, py) {
  newZoom = Math.min(Math.max(newZoom, 1), MAX_ZOOM);
  if (view) {
    const c = crop();
    const fx = Math.min(Math.max((px - view.dx) / view.dw, 0), 1);
    const fy = Math.min(Math.max((py - view.dy) / view.dh, 0), 1);
    const pointX = c.x + fx * c.w, pointY = c.y + fy * c.h;
    const nw = 1 / newZoom, nh = 1 / newZoom;
    cx = pointX - fx * nw + nw / 2;
    cy = pointY - fy * nh + nh / 2;
  }
  zoom = newZoom;
  changed();
}

async function poll() {
  while (!done) {
    try {
      const res = await fetch("/frame?t=" + TOKEN + "&after=" + lastNumber, { cache: "no-store" });
      if (done) break;
      if (res.status === 200) {
        lastNumber = Number(res.headers.get("X-Frame"));
        const next = await createImageBitmap(await res.blob());
        if (done) { next.close(); break; }
        if (frame && frame.close) frame.close();
        frame = next;
        draw();
      }
    } catch (e) {
      await new Promise(r => setTimeout(r, 500));
    }
  }
}

canvas.addEventListener("wheel", e => {
  if (done) return;
  e.preventDefault();
  const r = canvas.getBoundingClientRect();
  zoomTowards(zoom * (e.deltaY < 0 ? 1.15 : 1 / 1.15), e.clientX - r.left, e.clientY - r.top);
}, { passive: false });

let drag = null;
canvas.addEventListener("pointerdown", e => {
  if (done) return;
  drag = { x: e.clientX, y: e.clientY };
  canvas.setPointerCapture(e.pointerId);
  canvas.classList.add("dragging");
});
canvas.addEventListener("pointermove", e => {
  if (!drag || !view) return;
  const c = crop();
  cx -= (e.clientX - drag.x) / view.dw * c.w;
  cy -= (e.clientY - drag.y) / view.dh * c.h;
  drag = { x: e.clientX, y: e.clientY };
  changed();
});
const release = () => { drag = null; canvas.classList.remove("dragging"); };
canvas.addEventListener("pointerup", release);
canvas.addEventListener("pointercancel", release);
canvas.addEventListener("dblclick", e => {
  if (done) return;
  const r = canvas.getBoundingClientRect();
  if (zoom >= MAX_ZOOM - 0.01) { zoom = 1; changed(); }
  else zoomTowards(zoom * 2, e.clientX - r.left, e.clientY - r.top);
});
zoomSlider.addEventListener("input", () => {
  zoomTowards(Number(zoomSlider.value), canvas.clientWidth / 2, canvas.clientHeight / 2);
});
new ResizeObserver(draw).observe(canvas);

// Focus: autofocus by default, manual focus only for this time.
const af = document.getElementById("autofocus");
const focus = document.getElementById("focus");
let focusTimer = null;
af.addEventListener("change", () => {
  focus.disabled = af.checked;
  post("/control", { name: "focus_automatic_continuous", value: af.checked ? 1 : 0 });
  if (!af.checked) post("/control", { name: "focus_absolute", value: Number(focus.value) });
});
focus.addEventListener("input", () => {
  document.getElementById("focusvalue").textContent = focus.value;
  clearTimeout(focusTimer);
  focusTimer = setTimeout(() => post("/control", { name: "focus_absolute", value: Number(focus.value) }), 80);
});
fetch("/status?t=" + TOKEN).then(r => r.json()).then(s => {
  const k = s.controls;
  if (k.focus_automatic_continuous) document.getElementById("afrow").hidden = false;
  if (k.focus_absolute) {
    Object.assign(focus, { min: k.focus_absolute.min, max: k.focus_absolute.max,
                           step: k.focus_absolute.step, value: k.focus_absolute.value });
    document.getElementById("focusvalue").textContent = focus.value;
    document.getElementById("focusrow").hidden = false;
  }
});

function lockAll(locked) {
  document.querySelectorAll("button, input").forEach(e => e.disabled = locked);
  if (!locked) focus.disabled = af.checked;
}

async function take() {
  if (done) return;
  done = true;
  lockAll(true);
  const max = document.getElementById("max").checked;
  status(max ? "Retaking at max resolution, keep still..." : "Saving the photo...");
  const res = await post("/take", { max, crop: crop() });
  if (res.ok) {
    document.body.classList.add("done");
    frame = await createImageBitmap(await (await fetch(res.image)).blob());
    zoom = 1; cx = cy = 0.5;
    draw();
    document.getElementById("zoombadge").hidden = true;
    status("Done! Claude is looking now, you can close this tab.");
  } else {
    done = false;
    lockAll(false);
    status(res.error || "Something went wrong");
    poll();
  }
}

document.getElementById("take").addEventListener("click", take);
document.getElementById("reset").addEventListener("click", () => { zoom = 1; cx = cy = 0.5; changed(); });
document.getElementById("cancel").addEventListener("click", async () => {
  done = true;
  await post("/cancel");
  status("Cancelled, you can close this tab.");
  lockAll(true);
});
document.addEventListener("keydown", e => {
  if (done || e.target.tagName === "BUTTON" || e.target.type === "range") return;
  const step = 0.1 / zoom;
  const action = {
    " ": () => take(),
    "+": () => zoomTowards(zoom * 1.25, canvas.clientWidth / 2, canvas.clientHeight / 2),
    "-": () => zoomTowards(zoom / 1.25, canvas.clientWidth / 2, canvas.clientHeight / 2),
    "0": () => { zoom = 1; cx = cy = 0.5; changed(); },
    ArrowLeft: () => { cx -= step; changed(); }, ArrowRight: () => { cx += step; changed(); },
    ArrowUp: () => { cy -= step; changed(); }, ArrowDown: () => { cy += step; changed(); },
    f: () => { af.checked = !af.checked; af.dispatchEvent(new Event("change")); },
  }[e.key];
  if (action) { e.preventDefault(); action(); }
});

poll();
</script>
</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser(description="Live preview of the bench camera.")
    ap.add_argument("--question", default="", help="what Claude wants to look at, shown on the page")
    ap.add_argument("--camera", default=os.environ.get("TITTA_CAMERA", "C920"))
    ap.add_argument("--timeout", type=int, default=900, help="seconds before the page gives up")
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = ap.parse_args()

    result = subprocess.run([str(TITTA), "--camera", args.camera, "--device"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        return 1
    device = result.stdout.strip()
    size = preview_size(device)
    if size is None:
        log(f"{device} has no MJPEG mode, the live preview needs one (titta.sh still works)")
        return 1
    aspect = size[1] / size[0]

    token = secrets.token_urlsafe(16)
    camera = Camera(device, size)
    finished = threading.Event()
    outcome = {"code": 3, "image": None}
    current = {"crop": None}  # latest crop from the page, used by /take via curl

    def reset_camera_zoom():
        for name, k in read_controls(device, CAMERA_ZOOM).items():
            set_control(device, name, k["default"])

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def reply(self, code, ctype, data, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def json(self, code, data):
            self.reply(code, "application/json", json.dumps(data).encode())

        def query(self):
            return parse_qs(urlparse(self.path).query)

        def token_ok(self):
            given = self.headers.get("X-Token") or self.query().get("t", [""])[0]
            return secrets.compare_digest(given, token)

        def do_GET(self):
            path = urlparse(self.path).path
            if not self.token_ok():
                return self.reply(403, "text/plain", b"wrong token")
            if path == "/":
                page = (PAGE.replace("__TOKEN__", json.dumps(token))
                            .replace("__MAX_ZOOM__", str(MAX_ZOOM))
                            .replace("__QUESTION__", json.dumps(args.question).replace("<", "\\u003c")))
                return self.reply(200, "text/html; charset=utf-8", page.encode())
            if path == "/status":
                return self.json(200, {"controls": read_controls(device, FOCUS)})
            if path == "/frame":
                try:
                    after = int(self.query().get("after", ["0"])[0])
                except ValueError:
                    after = 0
                frame, number = camera.wait_for_new(after)
                if frame is None:
                    return self.reply(204, "text/plain", b"")
                return self.reply(200, "image/jpeg", frame, {"X-Frame": str(number)})
            self.reply(404, "text/plain", b"not found")

        def do_POST(self):
            path = urlparse(self.path).path
            if not self.token_ok():
                return self.json(403, {"ok": False, "error": "wrong token"})
            length = int(self.headers.get("Content-Length") or 0)
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self.json(400, {"ok": False, "error": "broken JSON"})

            if path == "/control":
                controls = read_controls(device, FOCUS)
                name, value = data.get("name"), data.get("value")
                k = controls.get(name)
                if k is None or not isinstance(value, int) or not k["min"] <= value <= k["max"]:
                    return self.json(400, {"ok": False, "error": f"invalid value for {name}"})
                if name == "focus_absolute":
                    set_control(device, "focus_automatic_continuous", 0)
                return self.json(200, {"ok": set_control(device, name, value)})

            if path == "/crop":
                current["crop"] = valid_crop(data)
                return self.json(200, {"ok": True})

            if path == "/cancel":
                outcome["code"] = 2
                self.json(200, {"ok": True})
                finished.set()
                return

            if path == "/take":
                crop = valid_crop(data["crop"]) if "crop" in data else current["crop"]
                return self.take(bool(data.get("max")), crop)

            self.json(404, {"ok": False, "error": "not found"})

        def take(self, max_resolution, crop):
            try:
                if max_resolution:
                    controls = read_controls(device, FOCUS)
                    af = controls.get("focus_automatic_continuous")
                    focus = controls.get("focus_absolute")
                    camera.stop()
                    command = [str(TITTA), "--camera", args.camera, "--max"]
                    if af and af["value"] == 0 and focus:
                        command += ["--focus-once", str(focus["value"])]
                    result = subprocess.run(command, capture_output=True, text=True)
                    if result.returncode != 0:
                        raise RuntimeError(result.stderr.strip() or "titta.sh failed")
                    full = Path(result.stdout.strip().splitlines()[-1])
                    # Always crop, even without zoom, so the photo has the preview's field.
                    path = save(full.read_bytes(), crop or {"x": 0, "y": 0, "w": 1, "h": 1}, aspect)
                    full.unlink(missing_ok=True)
                else:
                    jpeg = camera.sharpest()
                    if jpeg is None:
                        return self.json(503, {"ok": False, "error": "no frame from the camera yet"})
                    path = save(jpeg, crop, aspect)
            except RuntimeError as e:
                if camera.proc is None or camera.proc.poll() is not None:
                    camera.start()
                return self.json(500, {"ok": False, "error": str(e)})

            outcome.update(code=0, image=str(path))
            data = base64.b64encode(path.read_bytes()).decode()
            self.json(200, {"ok": True, "image": "data:image/jpeg;base64," + data})
            finished.set()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    url = f"http://127.0.0.1:{server.server_address[1]}/?t={token}"

    def stop(signum, _frame):
        outcome["code"] = 2
        finished.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    reset_camera_zoom()
    camera.start()
    time.sleep(1.5)
    if camera.error():
        log(f"could not start the camera: {camera.error()}")
        return 1

    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"preview is open at {url}")
    if not args.no_browser:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    if not finished.wait(args.timeout):
        log(f"no photo taken within {args.timeout} s, giving up")
    time.sleep(0.5)  # let the last reply to the page go out
    camera.stop()
    reset_camera_zoom()
    server.shutdown()

    if outcome["code"] == 0:
        print(outcome["image"], flush=True)
    elif outcome["code"] == 2:
        log("cancelled")
    return outcome["code"]


if __name__ == "__main__":
    sys.exit(main())
