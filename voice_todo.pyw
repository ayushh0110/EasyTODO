"""
Voice Todo - speak a todo with a global hotkey, see your list with another.

  Ctrl+Shift+R  hold to record, release to save (push-to-talk)
  Ctrl+Shift+T  show / hide the todo panel (top-right corner)

Runs in the system tray. Todos live in todos.json next to this file.
Hotkeys, model and language can be changed in config.json (created on first run).
"""
import ctypes
import importlib.util
import json
import logging
import math
import os
import queue
import sys
import threading
import time
import uuid
import winreg
from ctypes import wintypes
from datetime import datetime

import tkinter as tk
from tkinter import font as tkfont

import numpy as np
import pystray
import sounddevice as sd
from PIL import Image, ImageDraw

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(APP_DIR, "todos.json")
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
LOG_FILE = os.path.join(APP_DIR, "voice_todo.log")

DEFAULT_CONFIG = {
    "hotkey_record": "ctrl+shift+r",  # hold to record, release to save
    "hotkey_show": "ctrl+shift+t",
    "whisper_model": "small",      # tiny / base / small / medium / large-v3 ...
    "language": "en",              # null for auto-detect
    "device": "auto",              # auto / cuda / cpu
    "max_record_seconds": 120,
    "newest_first": True,             # list order in the panel
}

logging.basicConfig(
    filename=LOG_FILE, level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("voice_todo")
for noisy in ("httpx", "huggingface_hub", "faster_whisper"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

# ---------- palette ----------
BG = "#1e1f24"
BG_ROW = "#272830"
BG_ROW_HOVER = "#30323b"
FG = "#e8e8ec"
FG_DIM = "#8b8d98"
ACCENT = "#6c8cff"
RED = "#ff5c5c"
GREEN = "#4cd38a"


def load_config():
    cfg, saved = dict(DEFAULT_CONFIG), {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding="utf-8-sig") as f:
                saved = json.load(f)
            cfg.update(saved)
        except Exception:
            log.exception("bad config.json, using defaults")
            return cfg
    if set(cfg) - set(saved):  # write back so new options show up in the file
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    return cfg


def save_config(cfg):
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_FILE)


# ---------- start with Windows ----------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "EasyTODO"
OLD_STARTUP_LNK = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                               "Start Menu", "Programs", "Startup", "Voice Todo.lnk")


def launch_command():
    exe = sys.executable
    windowless = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(windowless):
        exe = windowless
    return f'"{exe}" "{os.path.abspath(__file__)}" --startup'


def autostart_value():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, RUN_NAME)[0]
    except FileNotFoundError:
        return None


def set_autostart(on):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass
    if os.path.exists(OLD_STARTUP_LNK):  # shortcut from the old add_to_startup.ps1
        os.remove(OLD_STARTUP_LNK)
    log.info("start with Windows: %s", "on" if on else "off")


def pretty_hotkey(hk):
    return "+".join(p.strip().capitalize() for p in hk.split("+"))


def fmt_time(iso):
    dt = datetime.fromisoformat(iso)
    days = (datetime.now().date() - dt.date()).days
    if days == 0:
        day = "Today"
    elif days == 1:
        day = "Yesterday"
    elif days < 7:
        day = dt.strftime("%A")
    else:
        day = dt.strftime("%d %b %Y")
    return f"{day}, {dt.strftime('%H:%M')}"


# ---------- storage ----------
class TodoStore:
    def __init__(self, path):
        self.path = path
        self.items = self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8-sig") as f:
                return json.load(f)
        except FileNotFoundError:
            return []
        except json.JSONDecodeError:
            backup = self.path + f".corrupt-{int(time.time())}"
            os.replace(self.path, backup)
            log.error("todos.json was corrupt, moved to %s", backup)
            return []

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.items, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    def _get(self, todo_id):
        return next((t for t in self.items if t["id"] == todo_id), None)

    def add(self, text):
        item = {
            "id": uuid.uuid4().hex[:12],
            "text": text,
            "created": datetime.now().isoformat(timespec="seconds"),
            "done": False,
            "done_at": None,
        }
        self.items.append(item)
        self.save()
        return item

    def toggle(self, todo_id):
        t = self._get(todo_id)
        if t:
            t["done"] = not t["done"]
            t["done_at"] = datetime.now().isoformat(timespec="seconds") if t["done"] else None
            self.save()

    def edit(self, todo_id, text):
        t = self._get(todo_id)
        if t and text:
            t["text"] = text
            self.save()

    def delete(self, todo_id):
        self.items = [t for t in self.items if t["id"] != todo_id]
        self.save()

    def clear_done(self):
        self.items = [t for t in self.items if not t["done"]]
        self.save()

    def open_count(self):
        return sum(1 for t in self.items if not t["done"])


# ---------- audio ----------
class Recorder:
    TARGET_SR = 16000

    MIN_SPEECH_RMS = 0.0025   # absolute floor for "someone is talking"
    NOISE_FACTOR = 5.0        # ...or this many times the background noise, whichever is higher

    def __init__(self):
        self.stream = None
        self.frames = []
        self.samplerate = self.TARGET_SR
        self.level = 0.0
        self.started = 0.0
        self.noise = None
        self.voiced = 0.0       # seconds of speech heard so far
        self.last_voice = 0.0   # time.time() of the last speech block

    def start(self):
        dev = sd.query_devices(kind="input")
        self.samplerate = int(dev["default_samplerate"])
        self.frames = []
        self.level = 0.0
        self.noise = None
        self.voiced = 0.0
        self.last_voice = 0.0
        self.started = time.time()
        self.stream = sd.InputStream(
            samplerate=self.samplerate, channels=1, dtype="float32", callback=self._cb,
            blocksize=int(self.samplerate * 0.03),
        )
        self.stream.start()

    def live(self):
        return bool(self.frames)

    def threshold(self):
        return max((self.noise or 0.0) * self.NOISE_FACTOR, self.MIN_SPEECH_RMS)

    def _cb(self, indata, frames, t, status):
        if not self.frames:
            self.first_audio = time.time()
        x = indata[:, 0].copy()
        self.frames.append(x)
        rms = float(np.sqrt(np.mean(x * x))) + 1e-7
        self.level = rms
        # background-noise tracker: drops instantly, rises slowly
        if self.noise is None or rms < self.noise:
            self.noise = rms
        else:
            self.noise += (rms - self.noise) * 0.002
        if time.time() - self.started < 0.3:  # ignore the hotkey's own key click
            return
        if rms > self.threshold():
            self.voiced += frames / self.samplerate
            self.last_voice = time.time()

    def heard_speech(self):
        return self.voiced >= 0.3

    def silence_for(self):
        return time.time() - self.last_voice if self.last_voice else 0.0

    def elapsed(self):
        return time.time() - self.started

    def stop(self):
        if self.stream:
            self.stream.stop()
            self.stream.close()
            self.stream = None
        if not self.frames:
            return np.zeros(0, dtype=np.float32)
        audio = np.concatenate(self.frames)
        if self.samplerate != self.TARGET_SR:
            n = int(len(audio) * self.TARGET_SR / self.samplerate)
            audio = np.interp(
                np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio
            ).astype(np.float32)
        return audio


# ---------- speech to text ----------
def _load_whisper(cfg):
    # Let ctranslate2 find the CUDA/cuDNN DLLs shipped with torch, if present.
    try:
        spec = importlib.util.find_spec("torch")
        if spec and spec.submodule_search_locations:
            lib = os.path.join(list(spec.submodule_search_locations)[0], "lib")
            if os.path.isdir(lib):
                os.add_dll_directory(lib)
                os.environ["PATH"] = lib + os.pathsep + os.environ.get("PATH", "")
    except Exception:
        pass
    from faster_whisper import WhisperModel

    attempts = []
    if cfg["device"] in ("auto", "cuda"):
        attempts.append(("cuda", "float16"))
    if cfg["device"] in ("auto", "cpu"):
        attempts.append(("cpu", "int8"))
    error = "no device to try"
    for device, ctype in attempts:
        try:
            t0 = time.time()
            try:  # use the cached model without touching the network
                model = WhisperModel(cfg["whisper_model"], device=device,
                                     compute_type=ctype, local_files_only=True)
            except Exception:
                model = WhisperModel(cfg["whisper_model"], device=device, compute_type=ctype)
            # warm-up: catches missing CUDA libs that only fail on first inference
            list(model.transcribe(np.zeros(16000, dtype=np.float32), language="en")[0])
            log.info("loaded whisper %s on %s in %.1fs", cfg["whisper_model"], device,
                     time.time() - t0)
            return model, device, None
        except Exception as e:
            log.warning("could not load model on %s: %s", device, e)
            error = str(e)
    return None, None, error


def whisper_worker(conn, cfg):
    """Runs in a child process so model loading/inference never stalls the UI or hotkeys."""
    model, device, error = _load_whisper(cfg)
    conn.send((device, error))
    while model is not None:
        try:
            audio = conn.recv()
        except (EOFError, OSError):  # parent went away
            break
        if audio is None:
            break
        try:
            segments, _ = model.transcribe(
                audio, language=cfg["language"], beam_size=5,
                vad_filter=True, condition_on_previous_text=False,
            )
            conn.send(("ok", " ".join(s.text.strip() for s in segments).strip()))
        except Exception as e:
            log.exception("transcribe failed")
            conn.send(("err", str(e)))
    logging.shutdown()
    os._exit(0)  # skip CUDA teardown, which can crash on Windows


class Transcriber:
    def __init__(self, cfg):
        import multiprocessing as mp
        self.ready = threading.Event()
        self.lock = threading.Lock()
        self.device = None
        self.error = None
        self.conn, child = mp.Pipe()
        self.proc = mp.Process(target=whisper_worker, args=(child, cfg), daemon=True)
        self.proc.start()
        threading.Thread(target=self._wait_ready, daemon=True).start()

    def _wait_ready(self):
        try:
            self.device, self.error = self.conn.recv()
        except Exception as e:
            self.error = f"worker died: {e}"
        self.ready.set()

    def transcribe(self, audio):
        self.ready.wait()
        if self.device is None:
            raise RuntimeError(f"Whisper model failed to load: {self.error}")
        if len(audio) < Recorder.TARGET_SR * 0.3:
            return ""
        with self.lock:
            self.conn.send(audio)
            kind, val = self.conn.recv()
        if kind == "err":
            raise RuntimeError(val)
        text = val
        if text.endswith(".") and not text.endswith(".."):
            text = text[:-1]
        if text:
            text = text[0].upper() + text[1:]
        return text

    def close(self):
        try:
            self.proc.kill()
        except Exception:
            pass


# ---------- global hotkeys (Win32 RegisterHotKey) ----------
class HotkeyThread:
    """Native system-wide hotkeys. Unlike low-level keyboard hooks, these never get
    dropped when Python is busy, and the combo is not passed on to other apps."""
    MODS = {"ctrl": 0x2, "control": 0x2, "alt": 0x1, "shift": 0x4, "win": 0x8}
    MOD_NOREPEAT = 0x4000
    WM_HOTKEY, WM_QUIT = 0x0312, 0x0012
    NAMED_KEYS = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "esc": 0x1B, "backspace": 0x08,
                  "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23,
                  "pageup": 0x21, "pagedown": 0x22, "up": 0x26, "down": 0x28,
                  "left": 0x25, "right": 0x27}

    def __init__(self, bindings, on_error):
        self.bindings = list(bindings.items())
        self.on_error = on_error
        self.thread_id = None
        self.failed = []                     # (hotkey, reason) that could not be registered
        self.registered = threading.Event()  # set once registration has been attempted
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    @classmethod
    def parse(cls, hotkey):
        mods, vk = cls.MOD_NOREPEAT, None
        for part in (p.strip().lower() for p in hotkey.split("+")):
            if part in cls.MODS:
                mods |= cls.MODS[part]
            elif part in cls.NAMED_KEYS:
                vk = cls.NAMED_KEYS[part]
            elif len(part) > 1 and part[0] == "f" and part[1:].isdigit():
                vk = 0x6F + int(part[1:])
            elif len(part) == 1:
                vk = ctypes.windll.user32.VkKeyScanW(ord(part)) & 0xFF
            else:
                raise ValueError(f"unknown key '{part}' in hotkey '{hotkey}'")
        if vk is None:
            raise ValueError(f"hotkey '{hotkey}' has no main key")
        return mods, vk

    MOD_VKS = {0x2: (0x11,), 0x1: (0x12,), 0x4: (0x10,), 0x8: (0x5B, 0x5C)}

    def _held(self, mods, vk):
        down = lambda k: ctypes.windll.user32.GetAsyncKeyState(k) & 0x8000
        if not down(vk):
            return False
        return all(any(down(k) for k in vks) for m, vks in self.MOD_VKS.items() if mods & m)

    def _run(self):
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        self.thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        callbacks = {}
        for i, (hk, cb) in enumerate(self.bindings, start=1):
            try:
                mods, vk = self.parse(hk)
                if not user32.RegisterHotKey(None, i, mods, vk):
                    raise OSError("already used by another app")
                callbacks[i] = (cb, mods, vk)
            except Exception as e:
                log.error("hotkey %s failed: %s", hk, e)
                self.failed.append((hk, str(e)))
                self.on_error(f"{pretty_hotkey(hk)} is unavailable ({e}). "
                              "Pick another one in ⚙ settings.")
        self.registered.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_HOTKEY and msg.wParam in callbacks:
                cb, mods, vk = callbacks[msg.wParam]
                if isinstance(cb, tuple):  # (on_press, on_release): push-to-talk
                    on_press, on_release = cb
                    on_press()
                    while self._held(mods, vk):  # until any key of the combo is let go
                        time.sleep(0.015)
                    on_release()
                else:
                    cb()
        for i in callbacks:
            user32.UnregisterHotKey(None, i)

    def stop(self):
        self.registered.wait(1.0)
        if self.thread_id:
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, self.WM_QUIT, 0, 0)
            self.thread.join(1.0)  # hotkeys are unregistered when the thread exits

    @classmethod
    def vk_to_token(cls, vk):
        if 0x41 <= vk <= 0x5A:
            return chr(vk).lower()
        if 0x30 <= vk <= 0x39:
            return chr(vk)
        if 0x70 <= vk <= 0x87:
            return f"f{vk - 0x6F}"
        return {v: k for k, v in cls.NAMED_KEYS.items()}.get(vk)


# ---------- tray icon ----------
def make_icon_image(recording=False):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=14, fill=RED if recording else ACCENT)
    if recording:
        d.ellipse((22, 22, 42, 42), fill="white")
    else:
        d.line((18, 33, 28, 43, 46, 22), fill="white", width=7, joint="curve")
    return img


# ---------- window helpers ----------
user32 = ctypes.windll.user32


def work_area():
    """Screen area without the taskbar: (left, top, right, bottom)."""
    rect = wintypes.RECT()
    user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
    return rect.left, rect.top, rect.right, rect.bottom


def hwnd_of(win):
    return user32.GetParent(win.winfo_id())


def style_popup(win, noactivate=False):
    """No taskbar button, Windows 11 rounded corners, optionally never takes focus."""
    win.update_idletasks()
    hwnd = hwnd_of(win)
    try:
        GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = -20, 0x80, 0x08000000
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE) | WS_EX_TOOLWINDOW
        if noactivate:
            ex |= WS_EX_NOACTIVATE
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)
    except Exception:
        pass
    try:
        pref = ctypes.c_int(2)  # DWMWA_WINDOW_CORNER_PREFERENCE = DWMWCP_ROUND
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref),
                                                   ctypes.sizeof(pref))
    except Exception:
        pass


class Slide:
    """Pops a borderless window out of the top-right corner (slide + fade), and back."""
    DX, DY = 34, -22   # start offset: a bit right of and above the final spot

    def __init__(self, root, win, alpha=1.0):
        self.root, self.win, self.alpha = root, win, alpha
        self.job = None
        self.visible = False
        self.target = (0, 0, 1, 1)

    def _cancel(self):
        if self.job:
            self.root.after_cancel(self.job)
            self.job = None

    def _geo(self, dx=0.0, dy=0.0):
        x, y, w, h = self.target
        self.win.geometry(f"{w}x{h}+{round(x + dx)}+{round(y + dy)}")

    def show(self, x, y, w, h):
        self.target = (x, y, w, h)
        if self.visible:
            if not self.job:  # already out: just move/resize
                self._geo()
            return
        self._cancel()
        self.visible = True
        self.win.attributes("-alpha", 0.0)
        self._geo(self.DX, self.DY)
        self.win.deiconify()
        self.win.lift()
        steps = 10

        def step(i):
            e = 1 - (1 - i / steps) ** 3  # ease-out
            self._geo(self.DX * (1 - e), self.DY * (1 - e))
            self.win.attributes("-alpha", self.alpha * e)
            self.job = self.root.after(14, step, i + 1) if i < steps else None
        step(1)

    def hide(self):
        if not self.visible:
            return
        self._cancel()
        self.visible = False
        steps = 7

        def step(i):
            e = (i / steps) ** 2  # ease-in
            self._geo(self.DX * e, self.DY * e)
            self.win.attributes("-alpha", self.alpha * (1 - e))
            if i < steps:
                self.job = self.root.after(14, step, i + 1)
            else:
                self.job = None
                self.win.withdraw()
        step(1)


# ---------- app ----------
BORDER = "#3a3c46"
HALO = {"rec": "#5c2a31", "busy": "#2b3766", "ok": "#1f4d36", "err": "#5c2a31", "info": "#33343d"}
DOT = {"rec": RED, "busy": ACCENT, "ok": GREEN, "err": RED, "info": FG_DIM}


class App:
    PW, PH = 290, 360   # todo panel size
    OW = 210            # "Listening" pill width
    MARGIN = 12         # gap from the screen corner

    def __init__(self):
        self.cfg = load_config()
        self.store = TodoStore(DATA_FILE)
        self.recorder = Recorder()
        self.transcriber = Transcriber(self.cfg)
        self.q = queue.Queue()
        self.state = "idle"   # idle | recording
        self.pending = 0      # clips waiting to be transcribed (handled one at a time, in order)
        self.jobs = queue.Queue()
        threading.Thread(target=self._transcribe_loop, daemon=True).start()
        self.last_toggle = 0.0
        self.held = False
        self.ov_hide_job = None
        self.ov_anim_job = None
        self.ov_mode = "info"
        self.ov_amp = 0.0
        self._text_labels = []

        self.root = tk.Tk()
        self.root.report_callback_exception = self._tk_error
        self.root.withdraw()
        self.f_normal = tkfont.Font(family="Segoe UI", size=9)
        self.f_done = tkfont.Font(family="Segoe UI", size=9, overstrike=1)
        self.f_small = tkfont.Font(family="Segoe UI", size=7)
        self.f_title = tkfont.Font(family="Segoe UI Semibold", size=11)
        self.f_pill = tkfont.Font(family="Segoe UI Semibold", size=9)
        self.show_done = tk.BooleanVar(value=True)

        self._build_panel()
        self._build_overlay()
        self._build_tray()

        try:
            if autostart_value() not in (None, launch_command()):
                set_autostart(True)
        except Exception:
            log.exception("could not refresh autostart entry")
        self.hotkeys = None
        self.capturing = None   # config key whose hotkey is being re-recorded in settings
        self._start_hotkeys()
        log.info("started; hotkeys %s / %s", self.cfg["hotkey_record"], self.cfg["hotkey_show"])

        self.root.after(30, self._poll)
        self.refresh()

    def _start_hotkeys(self):
        if self.hotkeys:
            self.hotkeys.stop()
        self.hotkeys = HotkeyThread({
            self.cfg["hotkey_record"]: (lambda: self.q.put(("rec_down", time.time())),
                                        lambda: self.q.put(("rec_up",))),
            self.cfg["hotkey_show"]: lambda: self.q.put(("toggle_window",)),
        }, on_error=lambda msg: self.q.put(("hotkey_error", msg)))

    def _corner(self):
        _, top, right, _ = work_area()
        return right - self.MARGIN, top + self.MARGIN

    # ----- todo panel -----
    def _build_panel(self):
        r = self.root
        r.title("Voice Todo")
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        r.configure(bg=BORDER)
        outer = tk.Frame(r, bg=BG)
        outer.pack(fill="both", expand=True, padx=1, pady=1)
        r.bind("<Escape>", lambda e: self.hide_window())
        r.bind("<FocusOut>", lambda e: r.after(150, self._hide_if_unfocused))

        head = tk.Frame(outer, bg=BG)
        head.pack(fill="x", padx=10, pady=(8, 4))
        tk.Label(head, text="Todos", font=self.f_title, bg=BG, fg=FG).pack(side="left")
        self.count_lbl = tk.Label(head, text="", font=self.f_small, bg=BG, fg=FG_DIM)
        self.count_lbl.pack(side="left", padx=(6, 0), pady=(4, 0))
        close = tk.Label(head, text="✕", font=self.f_normal, bg=BG, fg=FG_DIM, cursor="hand2")
        close.pack(side="right")
        close.bind("<Button-1>", lambda e: self.hide_window())
        self.mic_btn = tk.Label(head, text="●", font=self.f_normal, bg=BG, fg=RED,
                                cursor="hand2")
        self.mic_btn.pack(side="right", padx=(0, 10))
        self.mic_btn.bind("<Button-1>", lambda e: self.q.put(("toggle_record",)))
        self.gear_btn = tk.Label(head, text="⚙", font=self.f_normal, bg=BG, fg=FG_DIM,
                                 cursor="hand2")
        self.gear_btn.pack(side="right", padx=(0, 10))
        self.gear_btn.bind("<Button-1>", lambda e: self.toggle_settings())
        self.gear_btn.bind("<Enter>", lambda e: (self.gear_btn.config(fg=FG),
                                                 self._hint("hotkeys")))
        self.gear_btn.bind("<Leave>", lambda e: (self.gear_btn.config(
            fg=ACCENT if self.settings_open else FG_DIM), self._hint(None)))
        self.mic_btn.bind("<Enter>", lambda e: self._hint(
            "click to stop & save" if self.state == "recording" else "click to record"))
        self.mic_btn.bind("<Leave>", lambda e: self._hint(None))

        self.main_view = tk.Frame(outer, bg=BG)
        self.main_view.pack(fill="both", expand=True)
        self.settings_open = False
        self._build_settings(outer)
        outer = self.main_view

        self.entry = tk.Entry(outer, font=self.f_normal, bg=BG_ROW, fg=FG, insertbackground=FG,
                              relief="flat", highlightthickness=1, highlightbackground=BG_ROW,
                              highlightcolor=ACCENT)
        self.entry.pack(fill="x", padx=10, pady=(2, 6), ipady=3)
        self.entry.bind("<Return>", self._add_from_entry)
        self._placeholder(self.entry, "Add a todo…")

        self.hint_lbl = tk.Label(outer, font=self.f_small, bg=BG, fg="#5f616c",
                                 text=self._hint_text())
        self.hint_lbl.pack(side="bottom", pady=(0, 6))
        foot = tk.Frame(outer, bg=BG)
        foot.pack(side="bottom", fill="x", padx=10, pady=(4, 2))
        tk.Checkbutton(foot, text="Show done", variable=self.show_done, command=self.refresh,
                       bg=BG, fg=FG_DIM, selectcolor=BG_ROW, activebackground=BG,
                       activeforeground=FG, font=self.f_small, bd=0,
                       highlightthickness=0).pack(side="left")
        clr = tk.Label(foot, text="Clear done", font=self.f_small, bg=BG, fg=FG_DIM,
                       cursor="hand2")
        clr.pack(side="right")
        clr.bind("<Button-1>", lambda e: (self.store.clear_done(), self.refresh()))
        self.sort_btn = tk.Label(foot, text="", font=self.f_small, bg=BG, fg=FG_DIM,
                                 cursor="hand2")
        self.sort_btn.pack(side="left", padx=(10, 0))
        self.sort_btn.bind("<Button-1>", lambda e: self.toggle_order())
        self.sort_btn.bind("<Enter>", lambda e: self.sort_btn.config(fg=FG))
        self.sort_btn.bind("<Leave>", lambda e: self.sort_btn.config(fg=FG_DIM))

        body = tk.Frame(outer, bg=BG)
        body.pack(fill="both", expand=True, padx=(10, 4))
        self.canvas = tk.Canvas(body, bg=BG, highlightthickness=0, bd=0)
        self.sb = tk.Canvas(body, width=3, bg=BG, highlightthickness=0, bd=0)
        self.sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.configure(yscrollcommand=self._draw_scrollbar)
        self.list_frame = tk.Frame(self.canvas, bg=BG)
        self.list_win = self.canvas.create_window((0, 0), window=self.list_frame, anchor="nw")
        self.list_frame.bind("<Configure>",
                             lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._on_canvas_resize)
        r.bind_all("<MouseWheel>", self._on_wheel)

        self.panel = Slide(r, r)
        style_popup(r)

    def _hint(self, text):
        """Show a hover hint in place of the open/done count (None restores it)."""
        if text:
            self.count_lbl.config(text=text, fg=FG)
        else:
            self.count_lbl.config(text=self._count_text, fg=FG_DIM)

    def _hint_text(self):
        return (f"{pretty_hotkey(self.cfg['hotkey_record'])} talk  ·  "
                f"{pretty_hotkey(self.cfg['hotkey_show'])} list  ·  dbl-click edits")

    def toggle_order(self):
        self.cfg["newest_first"] = not self.cfg["newest_first"]
        save_config(self.cfg)
        self.refresh()

    # ----- settings view (⚙) -----
    def _build_settings(self, parent):
        v = self.settings_view = tk.Frame(parent, bg=BG)
        tk.Label(v, text="Hotkeys", font=self.f_pill, bg=BG, fg=FG,
                 anchor="w").pack(fill="x", padx=10, pady=(6, 2))
        tk.Label(v, text="Click a box, then press the new key combo.", font=self.f_small,
                 bg=BG, fg=FG_DIM, anchor="w").pack(fill="x", padx=10, pady=(0, 8))
        self.hk_fields = {}
        for key, label in (("hotkey_record", "Record  (hold to talk)"),
                           ("hotkey_show", "Show / hide this list")):
            tk.Label(v, text=label, font=self.f_small, bg=BG, fg=FG_DIM,
                     anchor="w").pack(fill="x", padx=10)
            f = tk.Label(v, text="", font=self.f_normal, bg=BG_ROW, fg=FG, anchor="w",
                         padx=8, pady=5, cursor="hand2", highlightthickness=1,
                         highlightbackground=BG_ROW, highlightcolor=BG_ROW)
            f.pack(fill="x", padx=10, pady=(2, 10))
            f.bind("<Button-1>", lambda e, k=key: self._start_capture(k))
            f.bind("<KeyPress>", lambda e, k=key: self._on_capture_key(e, k))
            self.hk_fields[key] = f
        self.autostart_var = tk.BooleanVar(value=False)
        tk.Checkbutton(v, text="Start with Windows", variable=self.autostart_var,
                       command=self._toggle_autostart, bg=BG, fg=FG, selectcolor=BG_ROW,
                       activebackground=BG, activeforeground=FG, font=self.f_normal, bd=0,
                       highlightthickness=0, cursor="hand2", anchor="w").pack(
            fill="x", padx=8, pady=(0, 6))
        self.hk_status = tk.Label(v, text="", font=self.f_small, bg=BG, fg=FG_DIM,
                                  anchor="w", justify="left", wraplength=self.PW - 30)
        self.hk_status.pack(fill="x", padx=10)
        links = tk.Frame(v, bg=BG)
        links.pack(side="bottom", fill="x", padx=10, pady=10)
        done = tk.Label(links, text="Done", font=self.f_small, bg=ACCENT, fg="white",
                        padx=12, pady=3, cursor="hand2")
        done.pack(side="right")
        done.bind("<Button-1>", lambda e: self.toggle_settings())
        reset = tk.Label(links, text="Reset to defaults", font=self.f_small, bg=BG,
                         fg=FG_DIM, cursor="hand2")
        reset.pack(side="left", pady=3)
        reset.bind("<Button-1>", lambda e: self._reset_hotkeys())

    def toggle_settings(self):
        if self.capturing:
            self._end_capture()
        self.settings_open = not self.settings_open
        if self.settings_open:
            self.main_view.pack_forget()
            self.settings_view.pack(fill="both", expand=True)
            self._show_hotkeys()
            self.autostart_var.set(autostart_value() is not None)
            self.hk_status.config(text="", fg=FG_DIM)
        else:
            self.settings_view.pack_forget()
            self.main_view.pack(fill="both", expand=True)
        self.gear_btn.config(fg=ACCENT if self.settings_open else FG_DIM)

    def _toggle_autostart(self):
        on = self.autostart_var.get()
        try:
            set_autostart(on)
            self.hk_status.config(text="Will start when you log in  ✓" if on else
                                  "Won't start automatically.", fg=GREEN if on else FG_DIM)
        except Exception as e:
            log.exception("autostart change failed")
            self.autostart_var.set(not on)
            self.hk_status.config(text=f"Couldn't change startup setting: {e}", fg=RED)

    def _show_hotkeys(self):
        for key, f in self.hk_fields.items():
            f.config(text=pretty_hotkey(self.cfg[key]), fg=FG, highlightbackground=BG_ROW,
                     highlightcolor=BG_ROW)

    def _start_capture(self, key):
        if self.capturing:
            self._end_capture()
        self.capturing = key
        self.hotkeys.stop()  # free the current combos so they can be pressed here
        f = self.hk_fields[key]
        f.config(text="Press keys…", fg=ACCENT, highlightbackground=ACCENT,
                 highlightcolor=ACCENT)
        f.focus_set()
        self.hk_status.config(text="Hold Ctrl / Alt / Shift / Win and press a key.  "
                                   "Esc cancels.", fg=FG_DIM)

    def _on_capture_key(self, e, key):
        if self.capturing != key:
            return None
        vk = e.keycode
        if vk == 0x1B:  # Esc
            self._end_capture()
            self.hk_status.config(text="Cancelled.", fg=FG_DIM)
            return "break"
        if vk in (0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C, 0x90, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5):
            return "break"  # a modifier on its own: wait for the main key
        token = HotkeyThread.vk_to_token(vk)
        if not token:
            self.hk_status.config(text="That key can't be used. Try a letter, digit or F-key.",
                                  fg=RED)
            return "break"
        down = lambda k: user32.GetAsyncKeyState(k) & 0x8000
        # modifier state from the key event itself (Tk on Windows: Shift 0x1, Ctrl 0x4,
        # Alt 0x20000), plus the live key state for the Win key
        mods = [name for name, bit, vks in (("ctrl", 0x4, (0x11,)), ("alt", 0x20000, (0x12,)),
                                            ("shift", 0x1, (0x10,)), ("win", 0, (0x5B, 0x5C)))
                if (e.state & bit) or any(down(k) for k in vks)]
        if not mods and not (token.startswith("f") and token[1:].isdigit()):
            self.hk_status.config(text="Add Ctrl, Alt, Shift or Win so normal typing "
                                       "isn't affected.", fg=RED)
            return "break"
        combo = "+".join(mods + [token])
        other = "hotkey_show" if key == "hotkey_record" else "hotkey_record"
        if combo == self.cfg[other]:
            self.hk_status.config(text=f"{pretty_hotkey(combo)} is already used for the "
                                       "other action.", fg=RED)
            return "break"
        old = self.cfg[key]
        self.cfg[key] = combo
        self._end_capture()
        if any(hk == combo for hk, _ in self.hotkeys.failed):
            self.cfg[key] = old  # taken by another app: go back to the previous one
            self._start_hotkeys()
            self._show_hotkeys()
            self.hk_status.config(text=f"{pretty_hotkey(combo)} is taken by another app. "
                                       f"Kept {pretty_hotkey(old)}.", fg=RED)
        else:
            save_config(self.cfg)
            log.info("hotkey %s -> %s", key, combo)
            self.hk_status.config(text=f"Saved  ✓  {pretty_hotkey(combo)} works now.",
                                  fg=GREEN)
        return "break"

    def _end_capture(self):
        """Stop listening for a new combo and re-register the (possibly new) hotkeys."""
        self.capturing = None
        self._start_hotkeys()
        self.hotkeys.registered.wait(1.0)
        self._show_hotkeys()
        self.hint_lbl.config(text=self._hint_text())
        self.refresh()

    def _reset_hotkeys(self):
        if self.capturing:
            self.capturing = None
        self.cfg["hotkey_record"] = DEFAULT_CONFIG["hotkey_record"]
        self.cfg["hotkey_show"] = DEFAULT_CONFIG["hotkey_show"]
        save_config(self.cfg)
        self._end_capture()
        self.hk_status.config(text="Back to the defaults.", fg=GREEN)

    def _draw_scrollbar(self, first, last):
        first, last = float(first), float(last)
        self.sb.delete("all")
        if last - first < 0.999:
            h = self.sb.winfo_height()
            self.sb.create_rectangle(0, first * h, 3, last * h, fill="#4a4c57", width=0)

    def _placeholder(self, entry, text):
        def show(_=None):
            if not entry.get():
                entry.insert(0, text)
                entry.config(fg=FG_DIM)

        def hide(_=None):
            if entry.cget("fg") == FG_DIM:
                entry.delete(0, "end")
                entry.config(fg=FG)
        entry.bind("<FocusIn>", hide, add="+")
        entry.bind("<FocusOut>", show, add="+")
        show()

    def _add_from_entry(self, _e=None):
        text = self.entry.get().strip()
        if text and self.entry.cget("fg") != FG_DIM:
            self.store.add(text)
            self.entry.delete(0, "end")
            self.refresh()

    def _on_canvas_resize(self, e):
        self.canvas.itemconfigure(self.list_win, width=e.width)
        for lbl in self._text_labels:
            lbl.configure(wraplength=max(e.width - 60, 80))

    def _on_wheel(self, e):
        if self.panel.visible and self.list_frame.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(int(-e.delta / 120), "units")

    def refresh(self):
        for w in self.list_frame.winfo_children():
            w.destroy()
        self._text_labels = []
        items = self.store.items
        newest = self.cfg["newest_first"]
        self.sort_btn.config(text="⇅ Newest first" if newest else "⇅ Oldest first")
        open_items = sorted((t for t in items if not t["done"]),
                            key=lambda t: t["created"], reverse=newest)
        done_items = sorted((t for t in items if t["done"]),
                            key=lambda t: t["done_at"] or "", reverse=newest)
        shown = open_items + (done_items if self.show_done.get() else [])

        n_open, n_done = len(open_items), len(done_items)
        self._count_text = f"{n_open} open · {n_done} done"
        self.count_lbl.config(text=self._count_text, fg=FG_DIM)
        if hasattr(self, "icon"):
            self.icon.title = f"Voice Todo — {n_open} open"

        if not shown:
            tk.Label(self.list_frame, bg=BG, fg=FG_DIM, font=self.f_small, justify="center",
                     text=f"\nNothing here yet.\n\nHold {pretty_hotkey(self.cfg['hotkey_record'])}"
                          "\nand say a todo.").pack(fill="x", pady=20)
        width = max(self.canvas.winfo_width() - 60, self.PW - 90)
        for t in shown:
            self._row(t, width)
        self.canvas.yview_moveto(0)

    def _row(self, t, width):
        row = tk.Frame(self.list_frame, bg=BG_ROW, padx=5, pady=4)
        row.pack(fill="x", pady=2, padx=(0, 4))
        row.columnconfigure(1, weight=1)

        var = tk.BooleanVar(value=t["done"])
        cb = tk.Checkbutton(row, variable=var, bg=BG_ROW, activebackground=BG_ROW,
                            selectcolor=BG, bd=0, highlightthickness=0, cursor="hand2",
                            command=lambda: (self.store.toggle(t["id"]), self.refresh()))
        cb.grid(row=0, column=0, rowspan=2, sticky="n", padx=(0, 3))

        txt = tk.Label(row, text=t["text"], bg=BG_ROW, fg=FG_DIM if t["done"] else FG,
                       font=self.f_done if t["done"] else self.f_normal,
                       wraplength=width, justify="left", anchor="w")
        txt.grid(row=0, column=1, sticky="we")
        self._text_labels.append(txt)

        stamp = fmt_time(t["created"])
        if t["done"] and t.get("done_at"):
            stamp += f"  ·  done {fmt_time(t['done_at'])}"
        ts = tk.Label(row, text=stamp, bg=BG_ROW, fg=FG_DIM, font=self.f_small, anchor="w")
        ts.grid(row=1, column=1, sticky="we")

        x = tk.Label(row, text="✕", bg=BG_ROW, fg=FG_DIM, font=self.f_small, cursor="hand2")
        x.grid(row=0, column=2, rowspan=2, sticky="ne", padx=(4, 0))
        x.bind("<Button-1>", lambda e: (self.store.delete(t["id"]), self.refresh()))
        x.bind("<Enter>", lambda e: x.config(fg=RED))
        x.bind("<Leave>", lambda e: x.config(fg=FG_DIM))

        txt.bind("<Double-Button-1>", lambda e: self._edit(row, txt, t))
        widgets = (row, txt, ts, cb, x)

        def hover(on):
            for w in widgets:
                w.config(bg=BG_ROW_HOVER if on else BG_ROW)
            cb.config(activebackground=BG_ROW_HOVER if on else BG_ROW)
        row.bind("<Enter>", lambda e: hover(True))
        row.bind("<Leave>", lambda e: hover(False))

    def _edit(self, row, label, t):
        ent = tk.Entry(row, font=self.f_normal, bg=BG, fg=FG, insertbackground=FG, relief="flat")
        ent.insert(0, t["text"])
        label.grid_remove()
        ent.grid(row=0, column=1, sticky="we")
        ent.focus_set()
        ent.select_range(0, "end")
        done = {"v": False}

        def commit(save):
            if done["v"]:
                return
            done["v"] = True
            if save:
                self.store.edit(t["id"], ent.get().strip())
            self.refresh()
        ent.bind("<Return>", lambda e: commit(True))
        ent.bind("<Escape>", lambda e: (commit(False), "break")[1])
        ent.bind("<FocusOut>", lambda e: commit(True))

    def _hide_if_unfocused(self):
        # clicked into another app -> tuck the panel away, like a tray flyout
        if self.panel.visible and not self.panel.job:
            if user32.GetForegroundWindow() != hwnd_of(self.root):
                self.hide_window()

    def toggle_window(self):
        if self.panel.visible:
            self.hide_window()
        else:
            self.show_window()

    def show_window(self):
        self.refresh()
        right, top = self._corner()
        self.panel.show(right - self.PW, top, self.PW, self.PH)
        try:
            user32.SetForegroundWindow(hwnd_of(self.root))
        except Exception:
            pass
        self.root.focus_force()
        self._place_overlay()

    def hide_window(self):
        if self.settings_open:
            self.toggle_settings()  # also re-enables hotkeys if a capture was in progress
        self.panel.hide()
        self._place_overlay()

    # ----- "Listening" pill -----
    def _build_overlay(self):
        o = self.ov_win = tk.Toplevel(self.root)
        o.withdraw()
        o.overrideredirect(True)
        o.attributes("-topmost", True)
        o.configure(bg=BORDER)
        inner = tk.Frame(o, bg=BG, padx=10, pady=8)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        self.ov_dot = tk.Canvas(inner, width=24, height=24, bg=BG, highlightthickness=0)
        self.ov_dot.pack(side="left", anchor="n")
        txt = tk.Frame(inner, bg=BG)
        txt.pack(side="left", fill="x", expand=True, padx=(8, 0))
        self.ov_title = tk.Label(txt, text="", font=self.f_pill, bg=BG, fg=FG, anchor="w")
        self.ov_title.pack(fill="x")
        self.ov_sub = tk.Label(txt, text="", font=self.f_small, bg=BG, fg=FG_DIM, anchor="w",
                               justify="left", wraplength=self.OW - 60)
        self.ov_sub.pack(fill="x")
        self.ov = Slide(self.root, o, alpha=0.96)
        style_popup(o, noactivate=True)

    def _place_overlay(self):
        if not self.ov.visible:
            return
        o = self.ov_win
        o.update_idletasks()
        h = o.winfo_reqheight()
        right, top = self._corner()
        y = top + self.PH + 8 if self.panel.visible else top
        self.ov.show(right - self.OW, y, self.OW, h)

    def overlay(self, title, sub="", mode="info", hide_after=None):
        if self.ov_hide_job:
            self.root.after_cancel(self.ov_hide_job)
            self.ov_hide_job = None
        self.ov_mode = mode
        self.ov_title.config(text=title)
        self.ov_sub.config(text=sub)
        if not self.ov.visible:
            self.ov.visible = False  # make _place_overlay animate it in
            o = self.ov_win
            o.update_idletasks()
            right, top = self._corner()
            y = top + self.PH + 8 if self.panel.visible else top
            self.ov.show(right - self.OW, y, self.OW, o.winfo_reqheight())
        else:
            self._place_overlay()
        if hide_after:
            self.ov_hide_job = self.root.after(hide_after, self.ov.hide)
        if not self.ov_anim_job:
            self._animate_dot()

    def _animate_dot(self):
        if not self.ov.visible:
            self.ov_anim_job = None
            return
        c, mode = self.ov_dot, self.ov_mode
        c.delete("all")
        if mode == "rec":
            amp = min(self.recorder.level / (self.recorder.threshold() * 4), 1.0)
            self.ov_amp = self.ov_amp * 0.55 + amp * 0.45
            halo = 6 + 6 * self.ov_amp
        elif mode == "busy":
            halo = 7 + 4 * (math.sin(time.time() * 7) + 1) / 2
        else:
            halo = 9
        c.create_oval(12 - halo, 12 - halo, 12 + halo, 12 + halo, fill=HALO[mode], width=0)
        c.create_oval(7, 7, 17, 17, fill=DOT[mode], width=0)
        if mode == "ok":
            c.create_line(9, 12, 11.5, 14.5, 15.5, 9.5, fill=BG, width=2)
        self.ov_anim_job = self.root.after(40, self._animate_dot)

    # ----- recording flow -----
    def toggle_record(self):
        now = time.time()
        if now - self.last_toggle < 0.4:
            return
        self.last_toggle = now
        if self.state == "idle":
            self.press_time = now
            self.start_recording()
        else:
            self.stop_recording()

    def start_recording(self, held=False):
        try:
            self.recorder.start()
        except Exception as e:
            log.exception("mic error")
            self.overlay("Microphone error", str(e), mode="err", hide_after=4000)
            return
        self.state = "recording"
        self.held = held
        self._set_recording_ui(True)
        self.overlay("Starting mic…", self._rec_sub(0), mode="busy")
        self.root.after(20, self._tick)

    def _rec_sub(self, secs):
        clock = f"{int(secs) // 60}:{int(secs) % 60:02d}"
        return f"{clock}  ·  " + ("release to save" if self.held else "click ■ to save")

    def _tick(self):
        if self.state != "recording":
            return
        r = self.recorder
        secs = r.elapsed()
        if secs >= self.cfg["max_record_seconds"]:
            self.stop_recording(reason="max length")
            return
        if r.live() and self.ov_mode != "rec":  # audio is flowing: go ahead and talk
            self.ov_mode = "rec"
            self.ov_title.config(text="Listening…")
        self.ov_sub.config(text=self._rec_sub(secs))
        self.root.after(50 if not r.live() else 100, self._tick)

    def stop_recording(self, reason="hotkey"):
        audio = self.recorder.stop()
        r = self.recorder
        log.info("timing: press->start %.0fms, start->first audio %.0fms",
                 (r.started - getattr(self, "press_time", r.started)) * 1000,
                 (getattr(r, "first_audio", r.started) - r.started) * 1000)
        log.info("recorded %.1fs (stopped by %s), peak %.3f, speech %.1fs",
                 len(audio) / Recorder.TARGET_SR, reason,
                 float(np.abs(audio).max()) if len(audio) else 0.0, self.recorder.voiced)
        self.state = "idle"
        self._set_recording_ui(False)
        self.pending += 1
        self.jobs.put(audio)
        self._show_transcribing()

    def _show_transcribing(self):
        if self.transcriber.ready.is_set():
            sub = f"{self.pending} clips queued" if self.pending > 1 else ""
        else:
            sub = "loading model…"
        self.overlay("Transcribing…", sub, mode="busy")

    def _transcribe_loop(self):
        while True:
            audio = self.jobs.get()
            try:
                self.q.put(("transcribed", self.transcriber.transcribe(audio), None))
            except Exception as e:
                log.exception("transcription failed")
                self.q.put(("transcribed", "", str(e)))

    def on_transcribed(self, text, err):
        self.pending -= 1
        if text and not err:
            self.store.add(text)
            self.refresh()
            log.info("added todo: %s", text)
        if self.state == "recording":  # keep the "Listening" pill up
            return
        if self.pending > 0 and not text:
            self._show_transcribing()
        elif err:
            self.overlay("Transcription failed", err, mode="err", hide_after=5000)
        elif not text:
            log.info("empty transcript, nothing saved")
            self.overlay("Didn't catch that", "nothing saved", mode="info", hide_after=2200)
        else:
            self.overlay("Added", text, mode="ok", hide_after=None if self.pending else 2800)
            if self.pending:
                self.root.after(1200, lambda: self.pending and self.state == "idle"
                                and self._show_transcribing())

    def _set_recording_ui(self, on):
        self.mic_btn.config(text="■" if on else "●")
        if hasattr(self, "icon"):
            self.icon.icon = make_icon_image(recording=on)

    # ----- tray -----
    def _build_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Show todos", lambda: self.q.put(("show_window",)), default=True),
            pystray.MenuItem("Start / stop recording",
                             lambda: self.q.put(("toggle_record",))),
            pystray.MenuItem("Open todo folder", lambda: os.startfile(APP_DIR)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda: self.q.put(("quit",))),
        )
        self.icon = pystray.Icon("voice_todo", make_icon_image(), "Voice Todo", menu)
        self.icon.run_detached()

    # ----- event loop glue -----
    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "toggle_record":
                    self.toggle_record()
                elif kind == "rec_down":
                    if self.state == "idle":
                        self.press_time = msg[1]
                        self.start_recording(held=True)
                elif kind == "rec_up":
                    # keep listening a moment so the last word isn't clipped
                    self.root.after(250, lambda: self.state == "recording"
                                    and self.stop_recording(reason="release"))
                elif kind == "toggle_window":
                    self.toggle_window()
                elif kind == "show_window":
                    self.show_window()
                elif kind == "transcribed":
                    self.on_transcribed(msg[1], msg[2])
                elif kind == "hotkey_error":
                    self.overlay("Hotkey problem", msg[1], mode="err", hide_after=8000)
                elif kind == "quit":
                    self.quit()
                    return
        except queue.Empty:
            pass
        self.root.after(30, self._poll)

    def _tk_error(self, exc, val, tb):
        log.error("tk callback error", exc_info=(exc, val, tb))

    def quit(self):
        try:
            self.hotkeys.stop()
            if self.state == "recording":
                self.recorder.stop()
            self.icon.stop()
            self.transcriber.close()
        finally:
            self.root.destroy()

    def run(self):
        self.root.mainloop()


def single_instance():
    ctypes.windll.kernel32.CreateMutexW(None, False, "VoiceTodo_SingleInstance_Mutex")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def main():
    sys.excepthook = lambda *a: log.error("uncaught", exc_info=a)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    if not single_instance():
        if "--startup" in sys.argv:
            return
        ctypes.windll.user32.MessageBoxW(None, "Voice Todo is already running (check the tray).",
                                         "Voice Todo", 0x40)
        return
    App().run()
    logging.shutdown()
    os._exit(0)  # skip CUDA/ctranslate2 teardown, which can crash on Windows


if __name__ == "__main__":
    main()
