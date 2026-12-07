import hashlib
import json
import os
import random
import threading
import time
import urllib.parse
import webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

def ensure_watchdog_installed():
    try:
        from watchdog.events import FileSystemEventHandler  # noqa: F401
        from watchdog.observers import Observer  # noqa: F401
        return
    except ImportError:
        pass

    import subprocess
    import sys
    import tkinter as _tk
    from tkinter import messagebox as _messagebox

    root = _tk.Tk()
    root.withdraw()

    ok = _messagebox.askyesno(
        "Missing dependency",
        "The watchdog package was not found.\n\nInstall it automatically now?\n\n"
        "The app will run:\n"
        f"{sys.executable} -m pip install watchdog"
    )
    if not ok:
        _messagebox.showerror("Installation cancelled", "watchdog is required for this app to work.")
        root.destroy()
        raise SystemExit(1)

    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "watchdog"])
    except Exception as exc:
        _messagebox.showerror(
            "Installation failed",
            "Automatic installation of watchdog failed.\n\n"
            f"Error: {exc}\n\n"
            "You can install it manually with:\n"
            f"{sys.executable} -m pip install watchdog"
        )
        root.destroy()
        raise SystemExit(1)

    _messagebox.showinfo("Installation complete", "watchdog was installed successfully.")
    root.destroy()

ensure_watchdog_installed()

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

APP_NAME = "SyncSlide for OBS"
HOST = "127.0.0.1"
PORT = 3210
DEFAULT_SLIDE_DURATION_MS = 5000
DEFAULT_FADE_DURATION_MS = 1000
DEFAULT_WEB_ROOT = str(Path.home() / "syncslide_obs_web")
SETTINGS_PATH = Path.home() / ".syncslide_obs_settings.json"
# The fixed shuffle order is kept here so it survives app restarts.
ORDER_PATH = Path.home() / ".syncslide_obs_order.json"
COUNTER_POSITIONS = ["bottom-right", "bottom-left", "top-right", "top-left"]
DEFAULT_COUNTER_SIZE = 14
DEFAULT_COUNTER_POSITION = "bottom-right"

def clean_counter_size(value) -> int:
    try:
        return min(200, max(6, int(float(str(value).strip().replace(",", ".")))))
    except (TypeError, ValueError):
        return DEFAULT_COUNTER_SIZE

def clean_counter_position(value) -> str:
    return value if value in COUNTER_POSITIONS else DEFAULT_COUNTER_POSITION
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".webm", ".ogv"}
ALLOWED_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
MEDIA_CONTENT_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp",
    # .m4v/.mov are served as video/mp4 so Chromium (OBS Browser Source) will play H.264 content.
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4",
    ".webm": "video/webm", ".ogv": "video/ogg",
}
STREAM_CHUNK_SIZE = 256 * 1024

HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>SyncSlide for OBS</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    html, body { margin:0; padding:0; width:100%; height:100%; background:#000; overflow:hidden; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
    #stage { position:relative; width:100vw; height:100vh; background:#000; }
    .slide { position:absolute; inset:0; width:100%; height:100%; object-fit:__OBJECT_FIT__; opacity:0; transition:opacity __FADE_DURATION_MS__ms ease-in-out; background:#000; }
    .slide.visible { opacity:1; }
    #counter { position:absolute; z-index:10; display:none; color:#fff; font-weight:600; line-height:1.2; padding:0.25em 0.55em; background:rgba(0,0,0,0.45); border-radius:0.35em; pointer-events:none; font-variant-numeric:tabular-nums; }
    #empty { position:absolute; inset:0; display:flex; align-items:center; justify-content:center; color:rgba(255,255,255,0.78); font-size:22px; text-align:center; padding:40px; }
  </style>
</head>
<body>
  <div id="stage"><div id="empty">No images or videos found in the selected folders.</div></div>
  <div id="counter"></div>
  <script>
    let slideDurationMs = __SLIDE_DURATION_MS__;
    let fadeDurationMs = __FADE_DURATION_MS__;
    let randomOrder = __RANDOM_ORDER__;
    let playMediaToEnd = __PLAY_MEDIA_TO_END__;
    let muteVideos = __MUTE_VIDEOS__;
    let showCounter = __SHOW_COUNTER__;
    let counterSize = __COUNTER_SIZE__;
    let counterPosition = "__COUNTER_POSITION__";
    let showNewNext = __SHOW_NEW_NEXT__;
    const COUNTER_MARGIN_PX = 12;
    // Version of this page's code. When the app reports a different version (the app
    // was updated while OBS kept this page open), reload at the next slide change.
    const PAGE_VERSION = "__PAGE_VERSION__";
    const RELOAD_MARKER_KEY = "syncslide_obs_reloaded_for";
    let pendingReload = false;
    const MANIFEST_REFRESH_MS = 3000;
    const CONFIG_REFRESH_MS = 1500;
    const MEDIA_LOAD_TIMEOUT_MS = 15000;
    const ERROR_SKIP_DELAY_MS = 1000;
    const VIDEO_STALL_GRACE_MS = 5000;

    // Manifest items: { name, url, type: "image" | "gif" | "video", duration_ms? }, in folder order.
    // manifestOrder is the app's fixed shuffle order (item keys). It only changes when files are
    // added/removed or when "Reshuffle now" is pressed (which bumps manifestOrderId).
    let manifestItems = [];
    let itemsByKey = new Map();
    let manifestOrder = [];
    let manifestOrderId = 0;
    let manifestSignature = "";
    let sequence = []; // play order in use: the fixed shuffle order, or folder order when shuffle is off
    // Playback position, saved to localStorage so a reload (OBS restart, source refresh,
    // scene change) resumes where it was:
    //   cursorKey/cursorIndex - the last item taken in sequence order (our place in the loop)
    //   passShown  - items shown in the current loop (for the counter)
    //   priority   - new files waiting to be shown next ("Show new files next")
    //   skipKeys   - items already shown early this loop; skipped when the loop reaches them
    //   knownKeys  - files seen before, to detect new ones
    //   queueOrderId - the shuffle order the position refers to
    const QUEUE_STORAGE_KEY = "syncslide_obs_queue_v2";
    let cursorKey = null;
    let cursorIndex = -1;
    let passShown = 0;
    let priority = [];
    let skipKeys = new Set();
    let knownKeys = new Set();
    let queueOrderId = null;
    let currentEl = null;
    let currentItem = null;
    let currentShownAt = 0;
    let advanceTimer = null;
    let loadToken = 0;

    function updateEmptyState() {
      const el = document.getElementById("empty");
      el.style.display = manifestItems.length ? "none" : "flex";
    }

    function updateCounter() {
      const el = document.getElementById("counter");
      if (!showCounter || !sequence.length) {
        el.style.display = "none";
        return;
      }
      el.textContent = `${Math.min(passShown, sequence.length)}/${sequence.length}`;
      el.style.fontSize = `${counterSize}px`;
      const [vertical, horizontal] = counterPosition.split("-");
      el.style.top = vertical === "top" ? `${COUNTER_MARGIN_PX}px` : "auto";
      el.style.bottom = vertical === "top" ? "auto" : `${COUNTER_MARGIN_PX}px`;
      el.style.left = horizontal === "left" ? `${COUNTER_MARGIN_PX}px` : "auto";
      el.style.right = horizontal === "left" ? "auto" : `${COUNTER_MARGIN_PX}px`;
      el.style.display = "block";
    }

    function itemKey(item) {
      return item.url.split("?")[0];
    }

    function saveQueueState() {
      try {
        localStorage.setItem(QUEUE_STORAGE_KEY, JSON.stringify({
          cursorKey, cursorIndex, passShown, priority, skip: [...skipKeys], known: [...knownKeys],
          orderId: queueOrderId, random: randomOrder,
        }));
      } catch (err) {
        console.error(err);
      }
    }

    // Restores saved position. Returns the saved shuffle flag, or undefined if nothing was saved.
    function loadQueueState() {
      try {
        const saved = JSON.parse(localStorage.getItem(QUEUE_STORAGE_KEY) || "null");
        if (saved && typeof saved === "object") {
          cursorKey = saved.cursorKey ?? null;
          cursorIndex = Number.isInteger(saved.cursorIndex) ? saved.cursorIndex : -1;
          passShown = Number.isInteger(saved.passShown) ? saved.passShown : 0;
          priority = Array.isArray(saved.priority) ? saved.priority : [];
          skipKeys = new Set(saved.skip || []);
          knownKeys = new Set(saved.known || []);
          queueOrderId = saved.orderId ?? null;
          return !!saved.random;
        }
      } catch (err) {
        console.error(err);
      }
      return undefined;
    }

    function rebuildSequence() {
      const ordered = randomOrder && manifestOrder.length ? manifestOrder.filter(k => itemsByKey.has(k)) : [];
      sequence = ordered.length ? ordered : manifestItems.map(itemKey);
    }

    function startLoop() {
      cursorKey = null;
      cursorIndex = -1;
      passShown = 0;
      skipKeys.clear();
    }

    // Index in `sequence` of the last item taken in order (-1 = start of the loop).
    function currentPosition() {
      if (cursorKey === null) return -1;
      const idx = sequence.indexOf(cursorKey);
      // If that file was deleted, continue from about the same place.
      return idx >= 0 ? idx : Math.min(cursorIndex, sequence.length) - 1;
    }

    function applyManifestChange() {
      const keys = manifestItems.map(itemKey);
      const keySet = new Set(keys);
      if (knownKeys.size && showNewNext) {
        for (const k of keys) {
          if (!knownKeys.has(k) && !priority.includes(k)) priority.push(k);
        }
      }
      priority = priority.filter(k => keySet.has(k));
      skipKeys = new Set([...skipKeys].filter(k => keySet.has(k)));
      knownKeys = keySet;
      if (queueOrderId !== manifestOrderId) {
        // "Reshuffle now" was pressed: start the new order from the top.
        if (queueOrderId !== null && randomOrder) startLoop();
        queueOrderId = manifestOrderId;
      }
      rebuildSequence();
      saveQueueState();
      updateCounter();
    }

    // Shuffle was switched on or off: continue from the same item in the other order.
    function onOrderModeChanged() {
      rebuildSequence();
      skipKeys.clear();
      passShown = currentPosition() + 1;
      saveQueueState();
      updateCounter();
    }

    function takeNextItem() {
      if (!sequence.length) return null;
      let pos = currentPosition();
      // New files jump the queue; they are skipped when the loop reaches their spot.
      while (showNewNext && priority.length) {
        const key = priority.shift();
        const item = itemsByKey.get(key);
        if (!item) continue;
        if (sequence.indexOf(key) > pos) {
          skipKeys.add(key);
          passShown += 1;
        }
        saveQueueState();
        return item;
      }
      for (let steps = 0; steps <= sequence.length * 2; steps++) {
        let next = pos + 1;
        if (next >= sequence.length) {
          // End of the loop: start over in the same order.
          next = 0;
          passShown = 0;
          skipKeys.clear();
        }
        pos = next;
        cursorKey = sequence[next];
        cursorIndex = next;
        if (skipKeys.has(cursorKey)) {
          skipKeys.delete(cursorKey);
          continue;
        }
        passShown += 1;
        saveQueueState();
        return itemsByKey.get(cursorKey);
      }
      return null;
    }

    async function fetchManifest() {
      const res = await fetch(`/manifest?t=${Date.now()}`, { cache: "no-store" });
      if (!res.ok) throw new Error("Manifest fetch failed");
      return await res.json();
    }

    async function fetchConfig() {
      // Report our place in the loop so the app can slot new files into the part not yet shown.
      const playing = encodeURIComponent(cursorKey || "");
      const res = await fetch(`/config?t=${Date.now()}&playing=${playing}`, { cache: "no-store" });
      if (!res.ok) throw new Error("Config fetch failed");
      return await res.json();
    }

    async function updateManifest() {
      try {
        const data = await fetchManifest();
        const newItems = data.items || data.images || [];
        const order = Array.isArray(data.order) ? data.order : [];
        const orderId = data.order_id ?? 0;
        const signature = `${newItems.map(i => i.url).join("|")}#${order.join("|")}#${orderId}`;
        if (signature !== manifestSignature) {
          manifestSignature = signature;
          manifestItems = newItems;
          itemsByKey = new Map(newItems.map(item => [itemKey(item), item]));
          manifestOrder = order;
          manifestOrderId = orderId;
          updateEmptyState();
          applyManifestChange();
        }
      } catch (err) {
        console.error(err);
      }
    }

    async function updateConfig() {
      try {
        const data = await fetchConfig();
        const newSlide = Math.max(1000, parseInt(data.slide_duration_ms || 5000, 10));
        const newFade = Math.max(0, parseInt(data.fade_duration_ms ?? 1000, 10));
        const newRandom = !!data.random_order;
        const newPlayToEnd = data.play_media_to_end === undefined ? playMediaToEnd : !!data.play_media_to_end;
        const newMute = data.mute_videos === undefined ? muteVideos : !!data.mute_videos;
        if (data.show_counter !== undefined) showCounter = !!data.show_counter;
        if (data.counter_size !== undefined) counterSize = Math.max(6, parseInt(data.counter_size, 10) || 14);
        if (data.counter_position) counterPosition = String(data.counter_position);
        if (data.show_new_next !== undefined) {
          showNewNext = !!data.show_new_next;
          if (!showNewNext) priority = [];
        }
        checkPageVersion(data.page_version);
        updateCounter();
        let reschedule = false;
        if (newSlide !== slideDurationMs) {
          slideDurationMs = newSlide;
          reschedule = true;
        }
        if (newFade !== fadeDurationMs) {
          fadeDurationMs = newFade;
        }
        if (newRandom !== randomOrder) {
          randomOrder = newRandom;
          onOrderModeChanged();
        }
        if (newPlayToEnd !== playMediaToEnd) {
          playMediaToEnd = newPlayToEnd;
          reschedule = true;
        }
        if (newMute !== muteVideos) {
          muteVideos = newMute;
          if (currentEl && currentEl.tagName === "VIDEO") currentEl.muted = muteVideos;
        }
        if (reschedule && currentItem) scheduleForCurrent();
      } catch (err) {
        console.error(err);
      }
    }

    function clearAdvanceTimer() {
      if (advanceTimer) {
        clearTimeout(advanceTimer);
        advanceTimer = null;
      }
    }

    function scheduleAdvance(ms) {
      clearAdvanceTimer();
      advanceTimer = setTimeout(showNextSlide, Math.max(0, ms));
    }

    function createElementFor(item) {
      if (item.type === "video") {
        const video = document.createElement("video");
        video.className = "slide";
        video.muted = muteVideos;
        video.playsInline = true;
        video.preload = "auto";
        video.src = item.url;
        return video;
      }
      const img = document.createElement("img");
      img.className = "slide";
      // Cache-bust so animated GIFs always start from their first frame.
      img.src = `${item.url}&cb=${Date.now()}`;
      return img;
    }

    function waitForReady(el, item) {
      return new Promise((resolve, reject) => {
        const timeout = setTimeout(() => reject(new Error(`Timed out loading ${item.name}`)), MEDIA_LOAD_TIMEOUT_MS);
        el.addEventListener(item.type === "video" ? "canplay" : "load", () => {
          clearTimeout(timeout);
          resolve();
        }, { once: true });
        el.addEventListener("error", () => {
          clearTimeout(timeout);
          reject(new Error(`Failed to load ${item.name}`));
        }, { once: true });
      });
    }

    async function startVideo(video) {
      video.muted = muteVideos;
      try {
        await video.play();
      } catch (err) {
        // Normal browsers block autoplay with sound; fall back to muted playback.
        if (!video.muted) {
          video.muted = true;
          try { await video.play(); } catch (err2) { console.error(err2); }
        } else {
          console.error(err);
        }
      }
    }

    function disposeElement(el) {
      if (el.tagName === "VIDEO") {
        el.onended = null;
        el.onerror = null;
        el.pause();
        el.removeAttribute("src");
        el.load();
      }
      el.remove();
    }

    // Decide when to move on from the item currently on screen.
    function scheduleForCurrent() {
      const item = currentItem;
      const el = currentEl;
      if (!item || !el) return;
      const elapsed = performance.now() - currentShownAt;

      if (item.type === "video") {
        el.onerror = () => {
          if (el === currentEl) scheduleAdvance(ERROR_SKIP_DELAY_MS);
        };
        if (playMediaToEnd) {
          // Play the video to the end; replay short clips until the slide duration is reached.
          el.loop = false;
          el.onended = () => {
            if (el !== currentEl) return;
            if (performance.now() - currentShownAt >= slideDurationMs) {
              showNextSlide();
            } else {
              el.currentTime = 0;
              el.play().catch(err => console.error(err));
            }
          };
          clearAdvanceTimer();
          // Safety net in case the video stalls and never fires "ended".
          if (Number.isFinite(el.duration) && el.duration > 0) {
            scheduleAdvance(slideDurationMs + el.duration * 1000 + VIDEO_STALL_GRACE_MS - elapsed);
          }
          return;
        }
        el.onended = null;
        el.loop = true;
        scheduleAdvance(slideDurationMs - elapsed);
        return;
      }

      let duration = slideDurationMs;
      if (item.type === "gif" && playMediaToEnd && item.duration_ms > 0) {
        // Show whole animation loops, at least as long as the slide duration.
        duration = Math.max(1, Math.ceil(slideDurationMs / item.duration_ms)) * item.duration_ms;
      }
      scheduleAdvance(duration - elapsed);
    }

    async function showItem(item) {
      const token = ++loadToken;
      clearAdvanceTimer();
      const el = createElementFor(item);
      el.style.transition = `opacity ${fadeDurationMs}ms ease-in-out`;
      document.getElementById("stage").appendChild(el);

      try {
        await waitForReady(el, item);
      } catch (err) {
        console.error(err);
        disposeElement(el);
        if (token === loadToken) scheduleAdvance(ERROR_SKIP_DELAY_MS);
        return;
      }
      if (token !== loadToken) { disposeElement(el); return; }

      if (item.type === "video") await startVideo(el);
      if (token !== loadToken) { disposeElement(el); return; }

      const previous = currentEl;
      currentEl = el;
      currentItem = item;
      currentShownAt = performance.now();
      void el.offsetWidth; // force layout so the opacity transition runs
      el.classList.add("visible");
      updateCounter();
      if (previous) setTimeout(() => disposeElement(previous), fadeDurationMs + 50);
      scheduleForCurrent();
    }

    function checkPageVersion(serverVersion) {
      if (!serverVersion || serverVersion === PAGE_VERSION || pendingReload) return;
      // Reload only once per server version, so a stale index.html can't cause a reload loop.
      try {
        if (sessionStorage.getItem(RELOAD_MARKER_KEY) === serverVersion) return;
        sessionStorage.setItem(RELOAD_MARKER_KEY, serverVersion);
      } catch (err) {
        return;
      }
      pendingReload = true;
      if (!currentItem) location.reload();
    }

    async function showNextSlide() {
      clearAdvanceTimer();
      if (pendingReload) {
        // The queue position is saved, so the reloaded page continues the current pass.
        location.reload();
        return;
      }
      await updateManifest();
      const item = takeNextItem();
      updateConfig(); // report the new position right away
      if (!item) {
        scheduleAdvance(slideDurationMs);
        return;
      }
      await showItem(item);
    }

    async function init() {
      // Restore the queue first so nothing below can overwrite the saved pass.
      const savedRandom = loadQueueState();
      await updateManifest();
      await updateConfig();
      if (savedRandom !== undefined && savedRandom !== randomOrder) onOrderModeChanged();
      updateEmptyState();
      updateCounter();
      setInterval(updateManifest, MANIFEST_REFRESH_MS);
      setInterval(updateConfig, CONFIG_REFRESH_MS);
      showNextSlide();
    }

    init();
  </script>
</body>
</html>
"""

# Changes whenever the page code changes (not when settings change), so open
# browser sources can tell they are running an outdated page.
PAGE_VERSION = hashlib.sha1(HTML_TEMPLATE.encode("utf-8")).hexdigest()[:12]

def render_index_html(slide_duration_ms: int, fade_duration_ms: int, object_fit: str, random_order: bool,
                      play_media_to_end: bool = True, mute_videos: bool = False,
                      show_counter: bool = True, counter_size: int = DEFAULT_COUNTER_SIZE,
                      counter_position: str = DEFAULT_COUNTER_POSITION, show_new_next: bool = False) -> str:
    html = HTML_TEMPLATE.replace("__SLIDE_DURATION_MS__", str(max(1000, int(slide_duration_ms))))
    html = html.replace("__FADE_DURATION_MS__", str(max(0, int(fade_duration_ms))))
    html = html.replace("__OBJECT_FIT__", "cover" if object_fit == "cover" else "contain")
    html = html.replace("__RANDOM_ORDER__", "true" if random_order else "false")
    html = html.replace("__PLAY_MEDIA_TO_END__", "true" if play_media_to_end else "false")
    html = html.replace("__MUTE_VIDEOS__", "true" if mute_videos else "false")
    html = html.replace("__SHOW_COUNTER__", "true" if show_counter else "false")
    html = html.replace("__COUNTER_SIZE__", str(clean_counter_size(counter_size)))
    html = html.replace("__COUNTER_POSITION__", clean_counter_position(counter_position))
    html = html.replace("__SHOW_NEW_NEXT__", "true" if show_new_next else "false")
    html = html.replace("__PAGE_VERSION__", PAGE_VERSION)
    return html

def _skip_gif_sub_blocks(f):
    while True:
        b = f.read(1)
        if not b:
            raise EOFError
        if b[0] == 0:
            return
        f.seek(b[0], 1)

def gif_animation_duration_ms(path: str) -> int:
    """Return the duration of one loop of an animated GIF in ms, or 0 for a still/invalid GIF."""
    frames = 0
    total_cs = 0
    pending_delay = None
    try:
        with open(path, "rb") as f:
            header = f.read(13)
            if len(header) < 13 or header[:6] not in (b"GIF87a", b"GIF89a"):
                return 0
            packed = header[10]
            if packed & 0x80:
                f.seek(3 * (2 ** ((packed & 0x07) + 1)), 1)
            while True:
                b = f.read(1)
                if not b or b == b"\x3b":
                    break
                if b == b"\x21":  # extension
                    label = f.read(1)
                    if label == b"\xf9":  # graphic control extension
                        size = f.read(1)
                        data = f.read(size[0]) if size else b""
                        if len(data) >= 3:
                            pending_delay = int.from_bytes(data[1:3], "little")
                    _skip_gif_sub_blocks(f)
                elif b == b"\x2c":  # image descriptor
                    desc = f.read(9)
                    if len(desc) < 9:
                        break
                    if desc[8] & 0x80:
                        f.seek(3 * (2 ** ((desc[8] & 0x07) + 1)), 1)
                    f.read(1)  # LZW minimum code size
                    _skip_gif_sub_blocks(f)
                    frames += 1
                    delay = pending_delay or 0
                    # Browsers render delays of 0-1 centiseconds as 100 ms.
                    total_cs += delay if delay > 1 else 10
                    pending_delay = None
                else:
                    break
    except (OSError, EOFError, IndexError):
        pass
    return total_cs * 10 if frames > 1 else 0

class ConfigState:
    def __init__(self):
        self.lock = threading.Lock()
        self.slide_duration_ms = DEFAULT_SLIDE_DURATION_MS
        self.fade_duration_ms = DEFAULT_FADE_DURATION_MS
        self.random_order = False
        self.play_media_to_end = True
        self.mute_videos = False
        self.show_counter = True
        self.counter_size = DEFAULT_COUNTER_SIZE
        self.counter_position = DEFAULT_COUNTER_POSITION
        self.show_new_next = False

    def set_values(self, slide_duration_ms: int, fade_duration_ms: int, random_order: bool,
                   play_media_to_end: bool = True, mute_videos: bool = False,
                   show_counter: bool = True, counter_size: int = DEFAULT_COUNTER_SIZE,
                   counter_position: str = DEFAULT_COUNTER_POSITION, show_new_next: bool = False):
        with self.lock:
            self.slide_duration_ms = max(1000, int(slide_duration_ms))
            self.fade_duration_ms = max(0, int(fade_duration_ms))
            self.random_order = bool(random_order)
            self.play_media_to_end = bool(play_media_to_end)
            self.mute_videos = bool(mute_videos)
            self.show_counter = bool(show_counter)
            self.counter_size = clean_counter_size(counter_size)
            self.counter_position = clean_counter_position(counter_position)
            self.show_new_next = bool(show_new_next)

    def get_json(self):
        with self.lock:
            return json.dumps({
                "slide_duration_ms": int(self.slide_duration_ms),
                "fade_duration_ms": int(self.fade_duration_ms),
                "random_order": bool(self.random_order),
                "play_media_to_end": bool(self.play_media_to_end),
                "mute_videos": bool(self.mute_videos),
                "show_counter": bool(self.show_counter),
                "counter_size": int(self.counter_size),
                "counter_position": self.counter_position,
                "show_new_next": bool(self.show_new_next),
                "page_version": PAGE_VERSION,
            }).encode("utf-8")

class ManifestState:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"items": [], "order": [], "order_id": 0, "updated": int(time.time())}
        self.image_dirs = []
        self._gif_cache = {}
        # Fixed shuffle order (item keys, i.e. URLs without the ?v= suffix). It is not
        # reshuffled when a loop ends; new files are slotted into the not-yet-shown part
        # of the loop, and "Reshuffle now" replaces it.
        self.order = []
        self.order_id = 0
        self.last_played = None  # key of the item the slideshow page last reported
        self._load_order()

    def _load_order(self):
        try:
            saved = json.loads(ORDER_PATH.read_text(encoding="utf-8"))
            self.order = [k for k in saved.get("order", []) if isinstance(k, str)]
            self.order_id = int(saved.get("order_id", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            self.order, self.order_id = [], 0

    def _save_order(self):
        try:
            ORDER_PATH.write_text(json.dumps({"order": self.order, "order_id": self.order_id}), encoding="utf-8")
        except OSError:
            pass

    def _reconcile_order(self, keys):
        """Drop deleted files from the order and slot new files in at random spots after the
        item currently playing, so they show up later in the current loop. Caller holds the lock."""
        if not keys:
            return  # nothing to play (e.g. folders not set yet): keep the saved order
        key_set = set(keys)
        if not self.order:
            new_order = list(keys)
            random.shuffle(new_order)
        else:
            new_order = [k for k in self.order if k in key_set]
            in_order = set(new_order)
            added = [k for k in keys if k not in in_order]
            if added:
                start = new_order.index(self.last_played) + 1 if self.last_played in in_order else 0
                for k in added:
                    new_order.insert(random.randint(start, len(new_order)), k)
        if new_order != self.order:
            self.order = new_order
            self._save_order()

    def set_last_played(self, key: str):
        if key:
            with self.lock:
                self.last_played = key

    def reshuffle(self):
        """Replace the fixed order with a fresh shuffle; open pages restart their loop."""
        with self.lock:
            keys = [urllib.parse.urlsplit(item["url"]).path for item in self.data["items"]] or list(self.order)
            random.shuffle(keys)
            if len(keys) > 1 and keys[0] == self.last_played:
                j = random.randrange(1, len(keys))
                keys[0], keys[j] = keys[j], keys[0]
            self.order = keys
            self.order_id += 1
            self.data = {**self.data, "order": list(self.order), "order_id": self.order_id}
            self._save_order()
            return len(keys)

    def set_dirs(self, image_dirs):
        with self.lock:
            self.image_dirs = list(image_dirs)
        self.rebuild()

    def is_servable(self, file_path: str) -> bool:
        """Only serve media files that live directly inside one of the configured folders."""
        if os.path.splitext(file_path)[1].lower() not in ALLOWED_EXTENSIONS:
            return False
        parent = os.path.normcase(os.path.dirname(os.path.abspath(file_path)))
        with self.lock:
            dirs = list(self.image_dirs)
        return any(parent == os.path.normcase(os.path.abspath(d)) for d in dirs if d)

    def _gif_duration(self, full_path: str, mtime: int) -> int:
        key = (full_path, mtime)
        if key not in self._gif_cache:
            self._gif_cache[key] = gif_animation_duration_ms(full_path)
        return self._gif_cache[key]

    def rebuild(self):
        items = []
        now_ts = int(time.time())
        seen = set()
        with self.lock:
            image_dirs = list(self.image_dirs)
        for image_dir in image_dirs:
            if not image_dir or not os.path.isdir(image_dir):
                continue
            files = []
            for name in os.listdir(image_dir):
                full_path = os.path.join(image_dir, name)
                ext = os.path.splitext(name)[1].lower()
                if os.path.isfile(full_path) and ext in ALLOWED_EXTENSIONS:
                    files.append(name)
            files.sort(key=lambda s: s.lower())
            for name in files:
                full_path = os.path.join(image_dir, name)
                dedupe_key = os.path.abspath(full_path)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                try:
                    mtime = int(os.path.getmtime(full_path))
                except OSError:
                    mtime = now_ts
                encoded_path = urllib.parse.quote(full_path)
                item = {"name": name, "url": f"/images/{encoded_path}?v={mtime}", "type": "image"}
                ext = os.path.splitext(name)[1].lower()
                if ext in VIDEO_EXTENSIONS:
                    item["type"] = "video"
                elif ext == ".gif":
                    duration_ms = self._gif_duration(full_path, mtime)
                    if duration_ms > 0:
                        item["type"] = "gif"
                        item["duration_ms"] = duration_ms
                items.append(item)
        keys = [urllib.parse.urlsplit(item["url"]).path for item in items]
        with self.lock:
            self._reconcile_order(keys)
            key_set = set(keys)
            order = [k for k in self.order if k in key_set]
            self.data = {"items": items, "order": order, "order_id": self.order_id, "updated": now_ts}

    def get_json(self):
        with self.lock:
            return json.dumps(self.data).encode("utf-8")

class SlideshowHandler(BaseHTTPRequestHandler):
    manifest_state = None
    config_state = None
    index_html_path = None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/":
            self._serve_index_html(); return
        if path == "/manifest":
            self._send_bytes(self.manifest_state.get_json(), "application/json; charset=utf-8"); return
        if path == "/config":
            playing = urllib.parse.parse_qs(parsed.query).get("playing", [""])[0]
            self.manifest_state.set_last_played(playing)
            self._send_bytes(self.config_state.get_json(), "application/json; charset=utf-8"); return
        if path.startswith("/images/"):
            encoded_path = path[len("/images/"):]
            file_path = urllib.parse.unquote(encoded_path)
            self._serve_media(file_path); return
        self.send_error(404, "Not found")

    def _serve_index_html(self):
        index_path = self.index_html_path
        if index_path and os.path.isfile(index_path):
            try:
                with open(index_path, "rb") as f:
                    data = f.read()
                self._send_bytes(data, "text/html; charset=utf-8")
                return
            except OSError as exc:
                self.send_error(500, f"Failed to read index.html: {exc}")
                return
        self._send_bytes(render_index_html(DEFAULT_SLIDE_DURATION_MS, DEFAULT_FADE_DURATION_MS, "contain", False).encode("utf-8"), "text/html; charset=utf-8")

    @staticmethod
    def _parse_range(range_header: str, size: int):
        """Parse a single 'bytes=start-end' range. Returns (start, end) or None if unsatisfiable."""
        if not range_header.startswith("bytes=") or "," in range_header or size <= 0:
            return None
        start_s, _, end_s = range_header[len("bytes="):].strip().partition("-")
        try:
            if start_s == "":  # suffix range: last N bytes
                length = int(end_s)
                if length <= 0:
                    return None
                return max(0, size - length), size - 1
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
        except ValueError:
            return None
        if start >= size or end < start:
            return None
        return start, min(end, size - 1)

    def _serve_media(self, file_path: str):
        file_path = os.path.abspath(file_path)
        if not self.manifest_state.is_servable(file_path) or not os.path.isfile(file_path):
            self.send_error(404, "File not found")
            return
        ext = os.path.splitext(file_path)[1].lower()
        content_type = MEDIA_CONTENT_TYPES.get(ext, "application/octet-stream")
        try:
            f = open(file_path, "rb")
        except OSError as exc:
            self.send_error(500, f"Failed to read file: {exc}")
            return
        with f:
            size = os.fstat(f.fileno()).st_size
            start, end = 0, size - 1
            status = 200
            range_header = self.headers.get("Range")
            if range_header:
                parsed = self._parse_range(range_header, size)
                if parsed is None:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start, end = parsed
                status = 206
            length = max(0, end - start + 1)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            f.seek(start)
            remaining = length
            try:
                while remaining > 0:
                    chunk = f.read(min(STREAM_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                # Browsers routinely abort video requests when seeking or switching slides.
                pass

    def _send_bytes(self, data: bytes, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        return

class AppHTTPServer(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR lets a second server bind a port that is already in
    # use, so two running copies of the app would silently share port 3210.
    allow_reuse_address = os.name != "nt"

class FolderWatcher(FileSystemEventHandler):
    DEBOUNCE_SECONDS = 1.0

    def __init__(self, manifest_state: ManifestState, on_change_callback):
        self.manifest_state = manifest_state
        self.on_change_callback = on_change_callback
        self._lock = threading.Lock()
        self._timer = None

    def on_any_event(self, event):
        # Reading files (e.g. streaming a video) must not trigger rebuilds.
        if event.event_type in ("opened", "closed_no_write"):
            return
        # Trailing debounce: rebuild once things settle, so the final state of a
        # burst of events (like copying a large video) is never missed.
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self.DEBOUNCE_SECONDS, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self):
        self.manifest_state.rebuild()
        if self.on_change_callback:
            self.on_change_callback()

    def cancel(self):
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

class ServerController:
    def __init__(self, manifest_state: ManifestState, config_state: ConfigState, on_change_callback=None):
        self.manifest_state = manifest_state
        self.config_state = config_state
        self.on_change_callback = on_change_callback
        self.httpd = None
        self.server_thread = None
        self.observers = []
        self.running = False

    def start(self, image_dirs, web_root_dir=None):
        if self.running:
            self.stop()
        self.manifest_state.set_dirs(image_dirs)
        handler_class = type("AppSlideshowHandler", (SlideshowHandler,), {})
        handler_class.manifest_state = self.manifest_state
        handler_class.config_state = self.config_state
        handler_class.index_html_path = os.path.join(web_root_dir, "index.html") if web_root_dir else None
        self.httpd = AppHTTPServer((HOST, PORT), handler_class)
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()
        for image_dir in image_dirs:
            if image_dir and os.path.isdir(image_dir):
                watcher = FolderWatcher(self.manifest_state, self.on_change_callback)
                observer = Observer()
                observer.schedule(watcher, image_dir, recursive=False)
                observer.start()
                self.observers.append((observer, watcher))
        self.running = True

    def update_config(self, *args, **kwargs):
        self.config_state.set_values(*args, **kwargs)

    def stop(self):
        for observer, watcher in self.observers:
            watcher.cancel()
            observer.stop()
            observer.join(timeout=2)
        self.observers = []
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if self.server_thread is not None:
            self.server_thread.join(timeout=2)
            self.server_thread = None
        self.running = False

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        self.resizable(False, False)
        self.manifest_state = ManifestState()
        self.config_state = ConfigState()
        self.server = ServerController(self.manifest_state, self.config_state, self.on_folder_change)
        self.status_var = tk.StringVar(value="Select one or more media folders and a web folder.")
        self.url_var = tk.StringVar(value=f"http://{HOST}:{PORT}")
        self.web_root_var = tk.StringVar(value=DEFAULT_WEB_ROOT)
        self.slide_seconds_var = tk.StringVar(value=str(DEFAULT_SLIDE_DURATION_MS // 1000))
        self.fade_ms_var = tk.StringVar(value=str(DEFAULT_FADE_DURATION_MS))
        self.fit_mode_var = tk.StringVar(value="contain")
        self.random_order_var = tk.BooleanVar(value=False)
        self.play_media_to_end_var = tk.BooleanVar(value=True)
        self.mute_videos_var = tk.BooleanVar(value=False)
        self.show_counter_var = tk.BooleanVar(value=True)
        self.show_new_next_var = tk.BooleanVar(value=False)
        self.counter_size_var = tk.StringVar(value=str(DEFAULT_COUNTER_SIZE))
        self.counter_position_var = tk.StringVar(value=DEFAULT_COUNTER_POSITION)
        self.autostart_var = tk.BooleanVar(value=False)
        self.load_settings()
        self.create_widgets()
        # Size the window to fit its contents (fonts scale with Windows display settings).
        self.update_idletasks()
        self.geometry(f"{max(1080, self.winfo_reqwidth())}x{self.winfo_reqheight()}")
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def create_widgets(self):
        pad = {"padx": 14, "pady": 8}
        ttk.Label(self, text=APP_NAME, font=("Arial", 18, "bold")).pack(anchor="w", **pad)
        ttk.Label(self, text="Multi-folder browser slideshow for OBS. Add one or more folders of images, GIFs or videos (mp4, mov, m4v, webm, ogv), then use the Browser Source URL below in OBS.", wraplength=1000, justify="left").pack(anchor="w", fill="x", **pad)

        folders_outer = ttk.LabelFrame(self, text="Media folders / playlist")
        folders_outer.pack(fill="both", padx=14, pady=8)
        folders_frame = ttk.Frame(folders_outer)
        folders_frame.pack(fill="both", expand=True, padx=10, pady=10)
        self.folder_list = tk.Listbox(folders_frame, height=7, width=100)
        self.folder_list.grid(row=0, column=0, rowspan=6, sticky="nsew")
        folders_frame.columnconfigure(0, weight=1)
        scrollbar = ttk.Scrollbar(folders_frame, orient="vertical", command=self.folder_list.yview)
        scrollbar.grid(row=0, column=1, rowspan=6, sticky="ns")
        self.folder_list.configure(yscrollcommand=scrollbar.set)
        ttk.Button(folders_frame, text="Add folder…", command=self.add_folder).grid(row=0, column=2, padx=(10, 0), sticky="ew")
        ttk.Button(folders_frame, text="Remove", command=self.remove_folder).grid(row=1, column=2, padx=(10, 0), sticky="ew")
        ttk.Button(folders_frame, text="Move up", command=self.move_folder_up).grid(row=2, column=2, padx=(10, 0), sticky="ew")
        ttk.Button(folders_frame, text="Move down", command=self.move_folder_down).grid(row=3, column=2, padx=(10, 0), sticky="ew")
        ttk.Button(folders_frame, text="Clear all", command=self.clear_folders).grid(row=4, column=2, padx=(10, 0), sticky="ew")

        config_frame = ttk.LabelFrame(self, text="Playback and output")
        config_frame.pack(fill="x", padx=14, pady=8)
        grid = ttk.Frame(config_frame)
        grid.pack(fill="x", padx=10, pady=10)
        for c in (1, 3, 5):
            grid.columnconfigure(c, weight=1)

        ttk.Label(grid, text="Web folder:").grid(row=0, column=0, sticky="w")
        ttk.Entry(grid, textvariable=self.web_root_var).grid(row=0, column=1, sticky="ew", padx=(8, 8))
        ttk.Button(grid, text="Browse…", command=self.choose_web_root).grid(row=0, column=2, sticky="w")
        ttk.Label(grid, text="OBS Browser URL:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(grid, textvariable=self.url_var, state="readonly").grid(row=1, column=1, sticky="ew", padx=(8, 8), pady=(8, 0))
        ttk.Button(grid, text="Copy URL", command=self.copy_url).grid(row=1, column=2, sticky="w", pady=(8, 0))
        ttk.Label(grid, text="Slide duration (sec):").grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Spinbox(grid, from_=1, to=3600, textvariable=self.slide_seconds_var, width=10, command=self.save_settings).grid(row=2, column=1, sticky="w", padx=(8, 8), pady=(8, 0))
        ttk.Label(grid, text="Fade duration (ms):").grid(row=2, column=2, sticky="w", pady=(8, 0))
        ttk.Spinbox(grid, from_=0, to=10000, textvariable=self.fade_ms_var, width=10, command=self.save_settings).grid(row=2, column=3, sticky="w", padx=(8, 8), pady=(8, 0))
        ttk.Label(grid, text="Media fit:").grid(row=2, column=4, sticky="w", pady=(8, 0))
        ttk.Combobox(grid, textvariable=self.fit_mode_var, values=["contain", "cover"], width=12, state="readonly").grid(row=2, column=5, sticky="w", padx=(8, 8), pady=(8, 0))
        ttk.Checkbutton(grid, text="Shuffle (fixed order, repeats each loop)", variable=self.random_order_var, command=self.save_settings).grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Checkbutton(grid, text="Play videos/GIFs to the end", variable=self.play_media_to_end_var, command=self.save_settings).grid(row=3, column=2, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Checkbutton(grid, text="Mute videos", variable=self.mute_videos_var, command=self.save_settings).grid(row=3, column=4, columnspan=2, sticky="w", pady=(10, 0))
        buttons = ttk.Frame(grid)
        ttk.Checkbutton(grid, text="Show new files next (then keep their spot)", variable=self.show_new_next_var, command=self.save_settings).grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Checkbutton(grid, text="Show shuffle counter (e.g. 5/120)", variable=self.show_counter_var, command=self.save_settings).grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(grid, text="Counter size (px):").grid(row=5, column=2, sticky="w", pady=(8, 0))
        ttk.Spinbox(grid, from_=6, to=200, textvariable=self.counter_size_var, width=10, command=self.save_settings).grid(row=5, column=3, sticky="w", padx=(8, 8), pady=(8, 0))
        ttk.Label(grid, text="Counter position:").grid(row=5, column=4, sticky="w", pady=(8, 0))
        ttk.Combobox(grid, textvariable=self.counter_position_var, values=COUNTER_POSITIONS, width=14, state="readonly").grid(row=5, column=5, sticky="w", padx=(8, 8), pady=(8, 0))
        buttons.grid(row=6, column=0, columnspan=6, sticky="w", pady=(12, 0))
        ttk.Button(buttons, text="Apply playback now", command=self.apply_timing_now).pack(side="left")
        ttk.Button(buttons, text="Open preview", command=self.open_preview).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Reshuffle now", command=self.reshuffle_now).pack(side="left", padx=(8, 0))

        runtime = ttk.Frame(self)
        runtime.pack(fill="x", padx=14, pady=8)
        self.start_button = ttk.Button(runtime, text="Start", command=self.start_server)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(runtime, text="Stop", command=self.stop_server, state="disabled")
        self.stop_button.pack(side="left", padx=(8, 0))
        ttk.Checkbutton(runtime, text="Start server automatically on launch", variable=self.autostart_var, command=self.save_settings).pack(side="left", padx=(14, 0))

        status_frame = ttk.LabelFrame(self, text="Status")
        status_frame.pack(fill="both", expand=True, padx=14, pady=8)
        ttk.Label(status_frame, textvariable=self.status_var, wraplength=1000, justify="left").pack(anchor="w", padx=10, pady=10)

        if self.autostart_var.get() and self.get_folders():
            self.after(300, self.start_server)

    def get_folders(self): return list(self.folder_list.get(0, tk.END))
    def set_folders(self, folders):
        self.folder_list.delete(0, tk.END)
        for folder in folders: self.folder_list.insert(tk.END, folder)

    def add_folder(self):
        folder = filedialog.askdirectory(initialdir=str(Path.home()), title="Select image folder")
        if folder and folder not in self.get_folders():
            self.folder_list.insert(tk.END, folder); self.save_settings(); self.status_var.set(f"Added folder: {folder}")

    def remove_folder(self):
        sel = self.folder_list.curselection()
        if not sel: return
        for idx in reversed(sel): self.folder_list.delete(idx)
        self.save_settings(); self.status_var.set("Selected folder removed.")

    def move_folder_up(self):
        sel = self.folder_list.curselection()
        if not sel or sel[0] == 0: return
        idx = sel[0]; value = self.folder_list.get(idx)
        self.folder_list.delete(idx); self.folder_list.insert(idx - 1, value); self.folder_list.selection_set(idx - 1); self.save_settings()

    def move_folder_down(self):
        sel = self.folder_list.curselection()
        if not sel or sel[0] >= self.folder_list.size() - 1: return
        idx = sel[0]; value = self.folder_list.get(idx)
        self.folder_list.delete(idx); self.folder_list.insert(idx + 1, value); self.folder_list.selection_set(idx + 1); self.save_settings()

    def clear_folders(self):
        self.folder_list.delete(0, tk.END); self.save_settings(); self.status_var.set("Playlist cleared.")

    def choose_web_root(self):
        initial = self.web_root_var.get() or str(Path.home())
        folder = filedialog.askdirectory(initialdir=initial, title="Select web folder")
        if folder:
            self.web_root_var.set(folder); self.save_settings(); self.status_var.set(f"Web folder selected: {folder}")

    def get_slide_duration_ms(self):
        try: seconds = int(float(self.slide_seconds_var.get().strip().replace(",", ".")))
        except Exception: seconds = DEFAULT_SLIDE_DURATION_MS // 1000
        seconds = max(1, seconds); self.slide_seconds_var.set(str(seconds)); return seconds * 1000

    def get_fade_duration_ms(self):
        try: ms = int(float(self.fade_ms_var.get().strip().replace(",", ".")))
        except Exception: ms = DEFAULT_FADE_DURATION_MS
        ms = max(0, ms); self.fade_ms_var.set(str(ms)); return ms

    def get_counter_values(self):
        size = clean_counter_size(self.counter_size_var.get())
        self.counter_size_var.set(str(size))
        return bool(self.show_counter_var.get()), size, clean_counter_position(self.counter_position_var.get())

    def ensure_index_html(self, web_root: str):
        os.makedirs(web_root, exist_ok=True)
        index_path = os.path.join(web_root, "index.html")
        html = render_index_html(self.get_slide_duration_ms(), self.get_fade_duration_ms(), self.fit_mode_var.get().strip() or "contain", self.random_order_var.get(),
                                 self.play_media_to_end_var.get(), self.mute_videos_var.get(), *self.get_counter_values(),
                                 show_new_next=self.show_new_next_var.get())
        created = not os.path.exists(index_path)
        with open(index_path, "w", encoding="utf-8") as f: f.write(html)
        return index_path, created

    def apply_timing_now(self):
        slide_ms = self.get_slide_duration_ms(); fade_ms = self.get_fade_duration_ms(); random_order = self.random_order_var.get()
        self.save_settings(); web_root = self.web_root_var.get().strip() or DEFAULT_WEB_ROOT
        try:
            index_path, _ = self.ensure_index_html(web_root)
            if self.server.running:
                self.server.update_config(slide_ms, fade_ms, random_order, self.play_media_to_end_var.get(), self.mute_videos_var.get(), *self.get_counter_values(),
                                 show_new_next=self.show_new_next_var.get())
                self.status_var.set(f"Playback updated immediately. Slide: {slide_ms // 1000}s | Fade: {fade_ms}ms | Random: {'On' if random_order else 'Off'} | index.html updated: {index_path}")
            else:
                self.status_var.set(f"Playback saved. Slide: {slide_ms // 1000}s | Fade: {fade_ms}ms | Random: {'On' if random_order else 'Off'} | index.html updated: {index_path}")
        except OSError as exc:
            messagebox.showerror("Update failed", f"Failed to update index.html.\n\n{exc}")

    def start_server(self):
        folders = self.get_folders(); web_root = self.web_root_var.get().strip() or DEFAULT_WEB_ROOT
        if not folders:
            messagebox.showwarning("Media folders missing", "Add at least one media folder first."); return
        for folder in folders:
            if not os.path.isdir(folder):
                messagebox.showerror("Error", f"Folder does not exist:\n{folder}"); return
        try:
            slide_ms = self.get_slide_duration_ms(); fade_ms = self.get_fade_duration_ms(); random_order = self.random_order_var.get()
            index_path, created = self.ensure_index_html(web_root)
            self.config_state.set_values(slide_ms, fade_ms, random_order, self.play_media_to_end_var.get(), self.mute_videos_var.get(), *self.get_counter_values(),
                                 show_new_next=self.show_new_next_var.get())
            self.server.start(folders, web_root)
            self.start_button.configure(state="disabled")
            self.stop_button.configure(state="normal")
            msg = "Server running. index.html created:" if created else "Server running. index.html updated:"
            self.status_var.set(f"{msg} {index_path} | Folders: {len(folders)} | Slide: {slide_ms // 1000}s | Fade: {fade_ms}ms | Random: {'On' if random_order else 'Off'}")
            self.save_settings()
        except OSError as exc:
            message = f"Could not start server.\n\n{exc}\n\nCheck that port {PORT} is not already in use."
            messagebox.showerror("Startup failed", message)

    def stop_server(self):
        self.server.stop()
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.status_var.set("Server stopped.")

    def open_preview(self): webbrowser.open(self.url_var.get())

    def reshuffle_now(self):
        count = self.manifest_state.reshuffle()
        if self.server.running:
            self.status_var.set(f"Reshuffled {count} files. OBS starts the new order at the next slide.")
        else:
            self.status_var.set(f"Reshuffled {count} files. The new order is used when the server starts.")

    def copy_url(self):
        self.clipboard_clear(); self.clipboard_append(self.url_var.get()); self.status_var.set("URL copied to clipboard.")

    def on_folder_change(self):
        self.after(0, lambda: self.status_var.set("Folders updated. New media is now visible in preview and OBS."))

    def load_settings(self):
        folders = []
        if SETTINGS_PATH.exists():
            try:
                data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
                folders = data.get("folders", [])
                self.web_root_var.set(data.get("web_root", DEFAULT_WEB_ROOT))
                self.slide_seconds_var.set(str(data.get("slide_seconds", DEFAULT_SLIDE_DURATION_MS // 1000)))
                self.fade_ms_var.set(str(data.get("fade_ms", DEFAULT_FADE_DURATION_MS)))
                self.fit_mode_var.set(data.get("fit_mode", "contain"))
                self.random_order_var.set(bool(data.get("random_order", False)))
                self.play_media_to_end_var.set(bool(data.get("play_media_to_end", True)))
                self.mute_videos_var.set(bool(data.get("mute_videos", False)))
                self.show_counter_var.set(bool(data.get("show_counter", True)))
                self.show_new_next_var.set(bool(data.get("show_new_next", False)))
                self.counter_size_var.set(str(clean_counter_size(data.get("counter_size", DEFAULT_COUNTER_SIZE))))
                self.counter_position_var.set(clean_counter_position(data.get("counter_position", DEFAULT_COUNTER_POSITION)))
                self.autostart_var.set(bool(data.get("autostart", False)))
            except Exception:
                self.web_root_var.set(DEFAULT_WEB_ROOT)
                self.slide_seconds_var.set(str(DEFAULT_SLIDE_DURATION_MS // 1000))
                self.fade_ms_var.set(str(DEFAULT_FADE_DURATION_MS))
                self.fit_mode_var.set("contain")
                self.random_order_var.set(False)
        else:
            self.web_root_var.set(DEFAULT_WEB_ROOT)
            self.slide_seconds_var.set(str(DEFAULT_SLIDE_DURATION_MS // 1000))
            self.fade_ms_var.set(str(DEFAULT_FADE_DURATION_MS))
            self.fit_mode_var.set("contain")
            self.random_order_var.set(False)
        self.after(0, lambda: self.set_folders(folders))

    def save_settings(self):
        try: slide_seconds = max(1, int(float(self.slide_seconds_var.get().strip().replace(",", "."))))
        except Exception:
            slide_seconds = DEFAULT_SLIDE_DURATION_MS // 1000; self.slide_seconds_var.set(str(slide_seconds))
        try: fade_ms = max(0, int(float(self.fade_ms_var.get().strip().replace(",", "."))))
        except Exception:
            fade_ms = DEFAULT_FADE_DURATION_MS; self.fade_ms_var.set(str(fade_ms))
        data = {
            "folders": self.get_folders(),
            "web_root": self.web_root_var.get().strip() or DEFAULT_WEB_ROOT,
            "slide_seconds": slide_seconds,
            "fade_ms": fade_ms,
            "fit_mode": self.fit_mode_var.get().strip() or "contain",
            "random_order": bool(self.random_order_var.get()),
            "play_media_to_end": bool(self.play_media_to_end_var.get()),
            "mute_videos": bool(self.mute_videos_var.get()),
            "show_counter": bool(self.show_counter_var.get()),
            "show_new_next": bool(self.show_new_next_var.get()),
            "counter_size": clean_counter_size(self.counter_size_var.get()),
            "counter_position": clean_counter_position(self.counter_position_var.get()),
            "autostart": bool(self.autostart_var.get()),
        }
        SETTINGS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def on_close(self):
        try: self.server.stop()
        finally: self.destroy()

if __name__ == "__main__":
    app = App()
    app.mainloop()
